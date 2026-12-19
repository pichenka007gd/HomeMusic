package com.eddyizm.tempus.homemusic

import android.animation.ValueAnimator
import android.content.Context
import android.graphics.Canvas
import android.graphics.Color
import android.graphics.Paint
import android.graphics.RectF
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
 * The player's seek bar as a scrolling waveform. The playhead is a thin bright stick pinned at [HEAD_SHARE] of the
 * width; the wave moves under it, so the sounding position always stands at the stick. Near the stick the wave is
 * full height, far from it it thins out (a gaussian falloff, not a line). While scrubbing or paused the stick turns
 * into a growing dot. Peaks are a stable curve of the track (seeded by its title), not decoded audio.
 */
@UnstableApi
class WaveTimeBar @JvmOverloads constructor(
    context: Context, attrs: AttributeSet? = null, defStyleAttr: Int = 0,
) : View(context, attrs, defStyleAttr), TimeBar {

    private companion object {
        const val HEAD_SHARE = 0.42f
        const val WAVE_SCREENS = 2.6f
        const val BAR_DP = 2.2f
        const val STEP_DP = 3.4f
        const val HEAD_DP = 3.2f
        const val DOT_DP = 5.5f
    }

    private val listeners = CopyOnWriteArraySet<TimeBar.OnScrubListener>()
    private val density = resources.displayMetrics.density
    private val barWidth = BAR_DP * density
    private val step = STEP_DP * density
    private val headWidth = HEAD_DP * density
    private val dotRadius = DOT_DP * density
    private val head = RectF()

    private val wavePaint = Paint(Paint.ANTI_ALIAS_FLAG).apply { strokeCap = Paint.Cap.ROUND }
    private val headPaint = Paint(Paint.ANTI_ALIAS_FLAG).apply {
        color = Color.parseColor("#3DDC84")
        setShadowLayer(6f * density, 0f, 0f, Color.parseColor("#803DDC84"))
    }
    private val dotPaint = Paint(Paint.ANTI_ALIAS_FLAG).apply { color = Color.parseColor("#3DDC84") }

    private var durationMs = 0L
    private var positionMs = 0L
    private var bufferedMs = 0L
    private var positionAt = 0L
    private var playing = false

    private var scrubbing = false
    private var scrubX = 0f
    private var scrubMs = 0L
    private var dotGrow = 0f
    private var dotAnimator: ValueAnimator? = null

    private var peaks = FloatArray(0)
    private var seed = 0

    init {
        isClickable = true
        isFocusable = true
    }

    /** A stable curve for the current track; the same track keeps the same wave across launches. */
    fun setCurve(text: String?) {
        val next = (text ?: "").hashCode()
        if (next == seed && peaks.isNotEmpty()) return
        seed = next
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
        peaks = smooth
        invalidate()
    }

    // --- TimeBar ---------------------------------------------------------------------------

    override fun setPosition(position: Long) {
        val now = SystemClock.elapsedRealtime()
        if (position != positionMs) playing = true
        else if (now - positionAt > 1200) playing = false
        positionMs = position.coerceAtLeast(0)
        positionAt = now
        invalidate()
    }

    override fun setBufferedPosition(bufferedPosition: Long) {
        bufferedMs = bufferedPosition
    }

    override fun setDuration(duration: Long) {
        durationMs = duration.coerceAtLeast(0)
        invalidate()
    }

    override fun getPreferredUpdateDelay(): Long = 250

    /** Keyboard stepping and ad markers are not used on this bar. */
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

    override fun onDraw(canvas: Canvas) {
        super.onDraw(canvas)
        if (width == 0 || height == 0) return
        val centerY = height / 2f
        val headX = width * HEAD_SHARE
        val waveWidth = width * WAVE_SCREENS
        val progress = if (durationMs > 0) displayMs().toFloat() / durationMs else 0f
        val radius = width * 0.30f
        val maxHalf = height * 0.36f

        if (peaks.isNotEmpty()) {
            var x = 0f
            while (x <= width) {
                val fraction = progress + (x - headX) / waveWidth
                if (fraction in 0f..1f) {
                    val index = (fraction * (peaks.size - 1)).toInt().coerceIn(0, peaks.size - 1)
                    val dx = x - headX
                    val taper = 0.10f + 0.90f * exp(-(dx / radius) * (dx / radius))
                    val half = peaks[index] * taper * maxHalf
                    val played = fraction <= progress
                    wavePaint.color = if (played) Color.argb(120, 61, 220, 132) else Color.argb(235, 61, 220, 132)
                    wavePaint.strokeWidth = barWidth
                    canvas.drawLine(x, centerY - half, x, centerY + half, wavePaint)
                }
                x += step
            }
        }

        val paused = scrubbing || !playing || durationMs == 0L
        if (paused) {
            val grow = 1f + 0.6f * dotGrow
            canvas.drawCircle(if (scrubbing) scrubX else headX, centerY, dotRadius * grow, dotPaint)
        } else {
            val flex = 0.10f * sin(SystemClock.elapsedRealtime() * 0.006f)
            val half = height * (0.34f + flex)
            head.set(headX - headWidth / 2f, centerY - half, headX + headWidth / 2f, centerY + half)
            canvas.drawRoundRect(head, headWidth, headWidth, headPaint)
        }
    }

    // --- touch ------------------------------------------------------------------------------

    private fun msAt(x: Float): Long {
        if (durationMs <= 0) return 0
        val headX = width * HEAD_SHARE
        val waveWidth = width * WAVE_SCREENS
        val progress = (displayMs().toFloat() / durationMs).coerceIn(0f, 1f)
        val fraction = (progress + (x - headX) / waveWidth).coerceIn(0f, 1f)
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
                scrubX = event.x.coerceIn(0f, width.toFloat())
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
        dotAnimator?.cancel()
        super.onDetachedFromWindow()
    }
}
