package com.eddyizm.tempus.homemusic

import android.os.SystemClock
import androidx.media3.common.C
import androidx.media3.exoplayer.audio.TeeAudioProcessor
import java.nio.ByteBuffer
import java.nio.ByteOrder
import kotlin.math.pow
import kotlin.math.sqrt

/**
 * The real peaks of the playing track, taken from the PCM the player decodes anyway: no second decode, no
 * request to the Hub. The bar shows the part behind the caret, so the samples already played are enough; a seek
 * flushes the sink and the tap starts over from the new position.
 */
object WaveTap : TeeAudioProcessor.AudioBufferSink {

    const val BUCKETS = 800
    private const val PUBLISH_MS = 250L

    /** The latest 0..1 peaks by track time; null until the first samples arrive. */
    @Volatile
    var snapshot: FloatArray? = null
        private set

    /** Where the playback is now, written by the bar's position updates. */
    @Volatile
    var positionMs: Long = 0

    private var durationMs: Long = 0
    private val sums = DoubleArray(BUCKETS)
    private val counts = IntArray(BUCKETS)
    private val peaks = FloatArray(BUCKETS)
    private var rate = 48000
    private var channels = 2
    private var encoding = C.ENCODING_PCM_16BIT
    private var baseMs = 0L
    private var frames = 0L
    private var publishedAt = 0L

    /** A new track: drop the previous curve and count from the current position. */
    @Synchronized
    fun startTrack() {
        durationMs = 0
        clear()
        baseMs = positionMs
        snapshot = null
    }

    /** The player reports the track length; the peaks are bucketed over it. */
    @Synchronized
    fun setDuration(duration: Long) {
        if (duration > 0 && duration != durationMs) {
            durationMs = duration
            clear()
            baseMs = positionMs
            snapshot = null
        }
    }

    override fun flush(sampleRateHz: Int, channelCount: Int, encoding: Int) {
        synchronized(this) {
            rate = sampleRateHz
            channels = channelCount
            this.encoding = encoding
            clear()
            baseMs = positionMs
            snapshot = null
        }
    }

    override fun handleBuffer(buffer: ByteBuffer) {
        try {
            synchronized(this) {
                val duration = durationMs
                if (duration <= 0) return
                // the bar's position is the truth: after a seek or when the player screen opens mid-track the
                // sample counter is re-based instead of drawing the fresh audio at the old place
                val expected = baseMs + frames * 1000 / rate
                if (kotlin.math.abs(expected - positionMs) > 2000) baseMs = positionMs - frames * 1000 / rate
                val copy = buffer.duplicate().order(ByteOrder.nativeOrder())
                val frameBytes = (if (encoding == C.ENCODING_PCM_FLOAT) 4 else 2) * channels
                if (frameBytes <= 0) return
                val total = copy.remaining() / frameBytes
                var i = 0
                while (i < total) {
                    var acc = 0.0
                    var c = 0
                    while (c < channels) {
                        val v = if (encoding == C.ENCODING_PCM_FLOAT) copy.float.toDouble() else copy.short / 32768.0
                        acc += v * v
                        c++
                    }
                    val ms = baseMs + frames * 1000 / rate
                    val bucket = (ms * BUCKETS / duration).toInt()
                    if (bucket in 0 until BUCKETS) {
                        sums[bucket] += acc / channels
                        counts[bucket]++
                    }
                    frames++
                    i++
                }
                val now = SystemClock.elapsedRealtime()
                if (now - publishedAt >= PUBLISH_MS) {
                    publishedAt = now
                    publish()
                }
            }
        } catch (e: Exception) {
            // the audio thread must never die because of the picture
            HubLog.w("WaveTap", "peaks: ${e.message ?: e.javaClass.simpleName}")
        }
    }

    @Synchronized
    private fun clear() {
        sums.fill(0.0)
        counts.fill(0)
        peaks.fill(0f)
        frames = 0
    }

    private fun publish() {
        var max = 0.0
        for (b in 0 until BUCKETS) {
            if (counts[b] == 0) continue
            val rms = sqrt(sums[b] / counts[b])
            peaks[b] = rms.toFloat()
            if (rms > max) max = rms
        }
        if (max <= 0.0) return
        val out = FloatArray(BUCKETS)
        for (b in 0 until BUCKETS) {
            out[b] = if (counts[b] == 0) 0f else (peaks[b] / max).toFloat().pow(0.5f)
        }
        snapshot = out
    }
}
