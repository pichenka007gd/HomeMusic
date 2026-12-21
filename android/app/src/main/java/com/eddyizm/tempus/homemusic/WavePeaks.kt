package com.eddyizm.tempus.homemusic

import android.content.Context
import android.media.MediaCodec
import android.media.MediaExtractor
import android.media.MediaFormat
import android.net.Uri
import androidx.media3.common.C
import androidx.media3.common.util.UnstableApi
import androidx.media3.datasource.DataSpec
import androidx.media3.datasource.cache.Cache
import androidx.media3.datasource.cache.ContentMetadata
import com.eddyizm.tempus.util.DownloadUtil
import com.eddyizm.tempus.util.StreamingCacheKeyFactory
import okhttp3.Request
import java.io.File
import java.nio.ByteBuffer
import java.nio.ByteOrder
import java.security.MessageDigest
import java.util.concurrent.Executors
import java.util.concurrent.atomic.AtomicInteger
import kotlin.math.pow
import kotlin.math.sqrt

/**
 * The whole track's peaks, decoded once on the phone and kept in the cache directory, so a seek anywhere shows
 * the real wave at once instead of only the part that has already played.
 *
 * The track is read from the phone's own copy when there is one (a download, or a stream the player has already
 * cached whole); otherwise it is fetched once. The peaks are cached per track, so this happens once per song.
 */
@UnstableApi
object WavePeaks {
    private const val TAG = "WavePeaks"
    const val BUCKETS = 800

    private val worker = Executors.newSingleThreadExecutor { r ->
        Thread(r, "wave-peaks").apply { priority = Thread.MIN_PRIORITY }
    }
    private val generation = AtomicInteger(0)
    @Volatile
    private var activeCall: okhttp3.Call? = null
    private val memory = object : LinkedHashMap<String, FloatArray>(4, 0.75f, true) {
        override fun removeEldestEntry(eldest: MutableMap.MutableEntry<String, FloatArray>?) = size > 4
    }

    /** [onReady] is called on the main thread, at most once per request, only if the request is still current. */
    fun request(context: Context, mediaId: String, uri: Uri?, onReady: (FloatArray) -> Unit) {
        val app = context.applicationContext
        cached(app, mediaId)?.let { onReady(it); return }
        val gen = generation.incrementAndGet()
        worker.execute {
            val peaks = decode(app, uri) ?: return@execute
            if (generation.get() != gen) return@execute
            store(app, mediaId, peaks)
            HomeMusic.main.post { if (generation.get() == gen) onReady(peaks) }
        }
    }

    /** Stops the running download/decode when the track changes. */
    fun cancel() {
        generation.incrementAndGet()
        activeCall?.cancel()
    }

    // --- cache ---------------------------------------------------------------------------------

    private fun cacheDir(context: Context): File = File(context.cacheDir, "waveforms").apply { mkdirs() }

    private fun cacheFile(context: Context, mediaId: String): File {
        val name = MessageDigest.getInstance("SHA-1").digest(mediaId.toByteArray())
            .joinToString("") { "%02x".format(it) }
        return File(cacheDir(context), "$name.txt")
    }

    private fun cached(context: Context, mediaId: String): FloatArray? {
        synchronized(memory) { memory[mediaId] }?.let { return it }
        return try {
            val file = cacheFile(context, mediaId)
            if (!file.isFile) return null
            val values = file.readText().trim().split(' ').map { it.toFloat() }.toFloatArray()
            if (values.size != BUCKETS) return null
            synchronized(memory) { memory[mediaId] = values }
            values
        } catch (e: Exception) {
            null
        }
    }

    private fun store(context: Context, mediaId: String, peaks: FloatArray) {
        try {
            cacheFile(context, mediaId).writeText(peaks.joinToString(" "))
            synchronized(memory) { memory[mediaId] = peaks }
        } catch (e: Exception) {
            HubLog.w(TAG, "store $mediaId: ${e.message}")
        }
    }

    // --- source --------------------------------------------------------------------------------

    private fun decode(context: Context, uri: Uri?): FloatArray? {
        if (uri == null) return null
        return when (uri.scheme) {
            "file", "content" -> decode { it.setDataSource(context, uri, null) }
            "http", "https", "homemusic-hub" -> {
                val span = cachedWhole(context, uri)
                if (span != null) {
                    decode { it.setDataSource(span.absolutePath) }
                } else {
                    val temp = download(context, uri) ?: return null
                    try {
                        decode { it.setDataSource(temp.absolutePath) }
                    } finally {
                        temp.delete()
                    }
                }
            }
            else -> null
        }
    }

    /** The stream is in the player's own cache whole: decode that file, no traffic. */
    private fun cachedWhole(context: Context, uri: Uri): File? = try {
        val cache = DownloadUtil.getStreamingCacheForPreload(context)
        val key = StreamingCacheKeyFactory().buildCacheKey(DataSpec.Builder().setUri(uri).build())
        val length = ContentMetadata.getContentLength(cache.getContentMetadata(key))
        if (length != C.LENGTH_UNSET.toLong() && length > 0 && cache.isCached(key, 0, length)) wholeSpan(cache, key) else null
    } catch (e: Exception) {
        null
    }

    private fun wholeSpan(cache: Cache, key: String): File? {
        val spans = cache.getCachedSpans(key)
        if (spans.size != 1) return null
        val span = spans.first()
        if (!span.isCached || span.isOpenEnded || span.position != 0L) return null
        return span.file
    }

    private fun download(context: Context, uri: Uri): File? {
        val url = if (uri.scheme == "homemusic-hub") {
            val ref = uri.getQueryParameter("ref") ?: return null
            HubLight.streamUrl(HubClient.baseUrl(), ref, light = false, fullOnly = true)
        } else {
            uri.toString()
        }
        val temp = File.createTempFile("wave-", ".audio", context.cacheDir)
        val call = HubClient.http.newCall(Request.Builder().url(url).build())
        activeCall = call
        return try {
            val response = call.execute()
            response.use {
                if (!it.isSuccessful) {
                    temp.delete()
                    return null
                }
                val body = it.body ?: run { temp.delete(); return null }
                body.byteStream().use { input -> temp.outputStream().use { output -> input.copyTo(output) } }
            }
            temp
        } catch (e: Exception) {
            HubLog.w(TAG, "download: ${e.message ?: e.javaClass.simpleName}")
            temp.delete()
            null
        } finally {
            if (activeCall === call) activeCall = null
        }
    }

    // --- decode --------------------------------------------------------------------------------

    private fun decode(source: (MediaExtractor) -> Unit): FloatArray? {
        val extractor = MediaExtractor()
        try {
            source(extractor)
            var track = -1
            var format: MediaFormat? = null
            for (i in 0 until extractor.trackCount) {
                val f = extractor.getTrackFormat(i)
                if (f.getString(MediaFormat.KEY_MIME).orEmpty().startsWith("audio/")) {
                    track = i
                    format = f
                    break
                }
            }
            if (track < 0 || format == null) return null
            val durationUs = if (format.containsKey(MediaFormat.KEY_DURATION)) format.getLong(MediaFormat.KEY_DURATION) else 0L
            if (durationUs <= 0) return null
            extractor.selectTrack(track)
            return decodeTrack(format, durationUs, extractor)
        } catch (e: Exception) {
            HubLog.w(TAG, "decode: ${e.message ?: e.javaClass.simpleName}")
            return null
        } finally {
            extractor.release()
        }
    }

    private fun decodeTrack(format: MediaFormat, durationUs: Long, extractor: MediaExtractor): FloatArray? {
        val mime = format.getString(MediaFormat.KEY_MIME) ?: return null
        val codec = MediaCodec.createDecoderByType(mime)
        val sums = DoubleArray(BUCKETS)
        val counts = IntArray(BUCKETS)
        val info = MediaCodec.BufferInfo()
        var rate = format.getInteger(MediaFormat.KEY_SAMPLE_RATE)
        var channels = format.getInteger(MediaFormat.KEY_CHANNEL_COUNT)
        var encoding = C.ENCODING_PCM_16BIT
        var frames = 0L
        var inputDone = false
        var outputDone = false
        var guard = 0
        val gen = generation.get()
        try {
            codec.configure(format, null, null, 0)
            codec.start()
            while (!outputDone && guard++ < 200_000) {
                if (generation.get() != gen) return null
                if (!inputDone) {
                    val inIndex = codec.dequeueInputBuffer(10_000)
                    if (inIndex >= 0) {
                        val buffer = codec.getInputBuffer(inIndex) ?: continue
                        val size = extractor.readSampleData(buffer, 0)
                        if (size < 0) {
                            codec.queueInputBuffer(inIndex, 0, 0, 0, MediaCodec.BUFFER_FLAG_END_OF_STREAM)
                            inputDone = true
                        } else {
                            codec.queueInputBuffer(inIndex, 0, size, extractor.sampleTime, 0)
                            extractor.advance()
                        }
                    }
                }
                val outIndex = codec.dequeueOutputBuffer(info, 10_000)
                if (outIndex == MediaCodec.INFO_OUTPUT_FORMAT_CHANGED) {
                    val out = codec.outputFormat
                    rate = out.getInteger(MediaFormat.KEY_SAMPLE_RATE)
                    channels = out.getInteger(MediaFormat.KEY_CHANNEL_COUNT)
                    if (out.containsKey(MediaFormat.KEY_PCM_ENCODING)) encoding = out.getInteger(MediaFormat.KEY_PCM_ENCODING)
                } else if (outIndex >= 0) {
                    if (info.size > 0) {
                        val buffer = codec.getOutputBuffer(outIndex)
                        if (buffer != null) {
                            buffer.position(info.offset)
                            buffer.limit(info.offset + info.size)
                            frames = accumulate(buffer, channels, encoding, rate, durationUs, frames, sums, counts)
                        }
                    }
                    codec.releaseOutputBuffer(outIndex, false)
                    if (info.flags and MediaCodec.BUFFER_FLAG_END_OF_STREAM != 0) outputDone = true
                }
            }
        } catch (e: Exception) {
            HubLog.w(TAG, "codec: ${e.message ?: e.javaClass.simpleName}")
            return null
        } finally {
            runCatching { codec.stop() }
            codec.release()
        }
        return normalize(sums, counts)
    }

    private fun accumulate(
        buffer: ByteBuffer, channels: Int, encoding: Int, rate: Int, durationUs: Long,
        startFrames: Long, sums: DoubleArray, counts: IntArray,
    ): Long {
        val copy = buffer.duplicate().order(ByteOrder.nativeOrder())
        val bytesPerSample = if (encoding == C.ENCODING_PCM_FLOAT) 4 else 2
        val frameBytes = bytesPerSample * channels
        if (frameBytes <= 0 || rate <= 0) return startFrames
        var frames = startFrames
        while (copy.remaining() >= frameBytes) {
            var acc = 0.0
            var c = 0
            while (c < channels) {
                val v = if (bytesPerSample == 4) copy.float.toDouble() else copy.short / 32768.0
                acc += v * v
                c++
            }
            val bucket = (frames * 1_000_000 / rate * BUCKETS / durationUs).toInt()
            if (bucket in 0 until BUCKETS) {
                sums[bucket] += acc / channels
                counts[bucket]++
            }
            frames++
        }
        return frames
    }

    private fun normalize(sums: DoubleArray, counts: IntArray): FloatArray? {
        var max = 0.0
        val rms = DoubleArray(BUCKETS)
        for (b in 0 until BUCKETS) {
            if (counts[b] == 0) continue
            rms[b] = sqrt(sums[b] / counts[b])
            if (rms[b] > max) max = rms[b]
        }
        if (max <= 0.0) return null
        return FloatArray(BUCKETS) { b -> if (counts[b] == 0) 0f else (rms[b] / max).toFloat().pow(0.5f) }
    }
}
