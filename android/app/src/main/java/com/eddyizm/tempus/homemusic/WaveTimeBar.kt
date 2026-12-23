package com.eddyizm.tempus.homemusic

import android.animation.ValueAnimator
import android.content.Context
import android.graphics.Canvas
import android.graphics.Color
import android.graphics.Paint
import android.graphics.RectF
import android.net.Uri
import android.os.SystemClock
import android.util.AttributeSet
import android.view.MotionEvent
import android.view.View
import androidx.media3.common.util.UnstableApi
import androidx.media3.ui.TimeBar
import java.util.concurrent.CopyOnWriteArraySet
import kotlin.math.abs
import kotlin.math.exp
import kotlin.math.sin

/**
 * The player's seek bar as a stretched waveform. The caret sits at the sounding position and travels with the
 * track; the played part is glued to it and grows to the left, drawn [ZOOM] times wider than the track itself, so
 * the waves are visible. Ahead of the caret only a faint line. Near the caret the wave is full height, far from it
 * it thins out. The caret's height follows the peak under it, so it pulses with the music. Paused or dragging, the
 * caret becomes a growing dot; a drag seeks.
 */
@UnstableApi
class WaveTimeBar @JvmOverloads constructor(
    context: Context, attrs: AttributeSet? = null, defStyleAttr: Int = 0,
) : View(context, attrs, defStyleAttr), TimeBar {

    private companion object {
        const val ZOOM = 6f          // the played part is drawn this many times wider than the whole track
        const val PAD_DP = 6f
        const val BAR_DP = 2.2f
        const val STEP_DP = 3.4f
        const val HEAD_DP = 3.2f
        const val DOT_DP = 5.5f
        const val TAPER_SHARE = 0.35f
    }

    private val listeners = CopyOnWriteArraySet<TimeBar.OnScrubListener>()
    private val density = resources.displayMetrics.density
    private val pad = PAD_DP * density
    private val barWidth = BAR_DP * density
    private val step = STEP_DP * density
    private val headWidth = HEAD_DP * density
    private val dotRadius = DOT_DP * density
    private val head = RectF()

    private val wavePaint = Paint(Paint.ANTI_ALIAS_FLAG).apply { strokeCap = Paint.Cap.ROUND }
    private val linePaint = Paint(Paint.ANTI_ALIAS_FLAG).apply { strokeWidth = density }
    private val headPaint = Paint(Paint.ANTI_ALIAS_FLAG).apply {
        color = Color.parseColor("#3DDC84")
        setShadowLayer(6f * density, 0f, 0f, Color.parseColor("#803DDC84"))
    }
    private val dotPaint = Paint(Paint.ANTI_ALIAS_FLAG).apply { color = Color.parseColor("#3DDC84") }

    private var durationMs = 0L
    private var positionMs = 0L
    private var positionAt = 0L
    private var playing = false

    private var scrubbing = false
    private var scrubX = 0f
    private var scrubMs = 0L
    private var dotGrow = 0f
    private var dotAnimator: ValueAnimator? = null

    /** Redraws the caret between the player's own position reports: 30 FPS, so it moves instead of jumping. */
    private var ticking = false
    private val caretTicker = object : Runnable {
        override fun run() {
            if (!playing || scrubbing || durationMs <= 0 || !isAttachedToWindow) {
                ticking = false
                return
            }
            invalidate()
            postDelayed(this, 33)
        }
    }

    private var fallback = FloatArray(0)     // a stable curve by the track's name, until the first samples
    private var full: FloatArray? = null     // the whole track, decoded on the phone
    private var trackId: String? = null
    private var seed = 0

    init {
        isClickable = true
        isFocusable = true
    }

    /** The current track: the whole wave is decoded once and kept, so a seek anywhere shows real peaks. */
    fun setTrack(context: Context, mediaId: String?, uri: Uri?) {
        trackId = mediaId
        full = null
        WavePeaks.cancel()
        invalidate()
        if (mediaId.isNullOrEmpty()) return
        WavePeaks.request(context, mediaId, uri) { peaks ->
            if (trackId == mediaId) {
                full = peaks
                invalidate()
            }
        }
    }

    /** A stable curve for the current track until the first decoded samples arrive. */
    fun setCurve(text: String?) {
        val next = (text ?: "").hashCode()
        if (next == seed && fallback.isNotEmpty()) return
        seed = next
        full = null
        WaveTap.startTrack()
        val rnd = java.util.Random((next.toLong() shl 32) xor next.toLong())
        val n = 900
        val raw = FloatArray(n) { 0.25f + rnd.nextFloat() * 0.75f }
        val smooth = FloatArray(n)
        var carry = 0f
        for (i in 0 until n) {
            carry = carry * 0.62f + raw[i] * 0.38f
            val arc = 0.45f + 0.55f * abs(sin(i * 0.035f + next * 0.001f))
            smooth[i] = (carry * arc).coerceIn(0.12f, 1f)
        }
        fallback = smooth
        invalidate()
    }

    // --- TimeBar ---------------------------------------------------------------------------

    override fun setPosition(position: Long) {
        WaveTap.positionMs = position
        val now = SystemClock.elapsedRealtime()
        if (position != positionMs) playing = true
        else if (now - positionAt > 1200) playing = false
        positionMs = position.coerceAtLeast(0)
        positionAt = now
        if (playing && !ticking) {
            ticking = true
            post(caretTicker)
        }
        invalidate()
    }

    override fun setBufferedPosition(bufferedPosition: Long) = Unit

    override fun setDuration(duration: Long) {
        durationMs = duration.coerceAtLeast(0)
        WaveTap.setDuration(durationMs)
        invalidate()
    }

    override fun getPreferredUpdateDelay(): Long = 33

    override fun setKeyTimeIncrement(time: Long) = Unit

    override fun setKeyCountIncrement(count: Int) = Unit

    override fun setAdGroupTimesMs(adGroupTimesMs: LongArray?, playedAdGroups: BooleanArray?, adGroupCount: Int) = Unit

    override fun addListener(listener: TimeBar.OnScrubListener) {
        listeners.add(listener)
    }

    override fun removeListener(listener: TimeBar.OnScrubListener) {
        listeners.remove(listener)
    }

    // --- drawing ----------------------------------------------------------------------------

    private fun displayMs(): Long {
        if (scrubbing) return scrubMs
        if (!playing || durationMs <= 0) return positionMs
        return (positionMs + (SystemClock.elapsedRealtime() - positionAt)).coerceAtMost(durationMs)
    }

    private fun peakAt(ms: Long): Float {
        val source = full ?: WaveTap.snapshot ?: fallback
        if (source.isEmpty() || durationMs <= 0) return 0.5f
        val index = (ms.toFloat() / durationMs * (source.size - 1)).toInt().coerceIn(0, source.size - 1)
        return source[index]
    }

    override fun onDraw(canvas: Canvas) {
        super.onDraw(canvas)
        if (width == 0 || height == 0) return
        val centerY = height / 2f
        val span = (width - 2 * pad).coerceAtLeast(1f)
        val progress = if (durationMs > 0) displayMs().toFloat() / durationMs else 0f
        val caretX = pad + if (scrubbing) (scrubX - pad).coerceIn(0f, span) else span * progress.coerceIn(0f, 1f)
        val now = displayMs()
        val pxPerMs = span / (durationMs.coerceAtLeast(1L)).toFloat() * ZOOM
        val radius = span * 0.30f
        val maxHalf = height * 0.38f

        // ahead of the caret: a faint line, the rest of the track is the Hub's business
        linePaint.color = Color.argb(60, 61, 220, 132)
        canvas.drawLine(caretX, centerY, width - pad, centerY, linePaint)

        // the played part, glued to the caret: x grows leftward from it, the track is stretched by ZOOM
        var x = caretX
        while (x >= pad) {
            val backMs = (caretX - x) / pxPerMs
            val ms = now - backMs.toLong()
            if (ms < 0) break
            val dx = caretX - x
            val taper = TAPER_SHARE + (1f - TAPER_SHARE) * exp(-(dx / radius) * (dx / radius))
            val half = peakAt(ms) * taper * maxHalf
            wavePaint.color = Color.argb(230, 61, 220, 132)
            wavePaint.strokeWidth = barWidth
            canvas.drawLine(x, centerY - half, x, centerY + half, wavePaint)
            x -= step
        }

        // the caret: pinned to the sounding position, its height follows the peak under it
        val paused = scrubbing || !playing || durationMs == 0L
        if (paused) {
            val grow = 1f + 0.6f * dotGrow
            canvas.drawCircle(if (scrubbing) caretX else caretX, centerY, dotRadius * grow, dotPaint)
        } else {
            // exactly the wave under it, so it never rises above the track and dips with a quiet moment
            val half = (peakAt(now) * maxHalf).coerceAtLeast(height * 0.02f)
            head.set(caretX - headWidth / 2f, centerY - half, caretX + headWidth / 2f, centerY + half)
            canvas.drawRoundRect(head, headWidth, headWidth, headPaint)
        }
    }

    // --- touch ------------------------------------------------------------------------------

    private fun msAt(x: Float): Long {
        if (durationMs <= 0) return 0
        val span = (width - 2 * pad).coerceAtLeast(1f)
        val fraction = ((x - pad) / span).coerceIn(0f, 1f)
        return (fraction * durationMs).toLong()
    }

    override fun onTouchEvent(event: MotionEvent): Boolean {
        if (!isEnabled || durationMs <= 0) return false
        when (event.actionMasked) {
            MotionEvent.ACTION_DOWN -> {
                scrubbing = true
                scrubX = event.x
                scrubMs = msAt(event.x)
                growDot(true)
                listeners.forEach { it.onScrubStart(this, scrubMs) }
                invalidate()
                parent?.requestDisallowInterceptTouchEvent(true)
                return true
            }
            MotionEvent.ACTION_MOVE -> if (scrubbing) {
                scrubX = event.x.coerceIn(pad, width - pad)
                scrubMs = msAt(scrubX)
                listeners.forEach { it.onScrubMove(this, scrubMs) }
                invalidate()
                return true
            }
            MotionEvent.ACTION_UP, MotionEvent.ACTION_CANCEL -> if (scrubbing) {
                scrubbing = false
                growDot(false)
                listeners.forEach { it.onScrubStop(this, scrubMs, event.actionMasked == MotionEvent.ACTION_CANCEL) }
                invalidate()
                parent?.requestDisallowInterceptTouchEvent(false)
                return true
            }
        }
        return super.onTouchEvent(event)
    }

    private fun growDot(grow: Boolean) {
        dotAnimator?.cancel()
        dotAnimator = ValueAnimator.ofFloat(dotGrow, if (grow) 1f else 0f).apply {
            duration = 180
            addUpdateListener { dotGrow = it.animatedValue as Float; invalidate() }
            start()
        }
    }

    // --- animation --------------------------------------------------------------------------

    private val ticker = object : Runnable {
        override fun run() {
            invalidate()
            postOnAnimation(this)
        }
    }

    override fun onAttachedToWindow() {
        super.onAttachedToWindow()
        postOnAnimation(ticker)
    }

    override fun onDetachedFromWindow() {
        removeCallbacks(ticker)
        removeCallbacks(caretTicker)
        ticking = false
        dotAnimator?.cancel()
        super.onDetachedFromWindow()
    }
}
