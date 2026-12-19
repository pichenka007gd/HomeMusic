package com.eddyizm.tempus.homemusic

import android.content.Context
import android.content.SharedPreferences
import android.net.ConnectivityManager
import android.net.Network
import android.net.NetworkCapabilities
import android.os.Build
import android.util.Log
import com.eddyizm.tempus.BuildConfig
import org.json.JSONObject
import java.io.File
import java.io.RandomAccessFile
import java.text.SimpleDateFormat
import java.util.Date
import java.util.Locale
import java.util.concurrent.LinkedBlockingQueue

/**
 * The app's own log: one JSONL file per day under filesDir/logs, kept for a week; the unsent tail goes to the Hub
 * once a day over Wi-Fi (see [HubLogWorker]). Logcat keeps working exactly as before.
 */
object HubLog {
    private const val TAG = "HubLog"
    private const val DIR = "logs"
    private const val KEEP_MS = 7L * 24 * 60 * 60 * 1000
    private const val QUEUE = 5000
    private const val MAX_MSG = 4000
    private const val MAX_STACK = 12000
    private const val PREFS = "homemusic_log"
    private const val SENT_PREFIX = "sent:"

    /** One file's unsent lines; [end] is the byte offset the next upload starts from. */
    class Batch(val name: String, val end: Long, val text: String)

    private val lock = Any()
    private val queue = LinkedBlockingQueue<String>(QUEUE)
    private val day = SimpleDateFormat("yyyy-MM-dd", Locale.US)

    @Volatile private var dir: File? = null
    @Volatile private var prefs: SharedPreferences? = null
    @Volatile private var lastNetwork: String? = null
    @Volatile private var app: Context? = null
    @Volatile private var lastUploadAsk = 0L

    /** Call once at start: creates the folder, drops week-old files, catches uncaught exceptions. */
    @JvmStatic
    fun install(context: Context) {
        if (dir != null) return
        synchronized(lock) {
            if (dir != null) return
            val folder = File(context.filesDir, DIR).apply { mkdirs() }
            app = context.applicationContext
            prefs = context.getSharedPreferences(PREFS, Context.MODE_PRIVATE)
            dir = folder
            prune(folder)
            Thread({ drain() }, "hub-log").apply { isDaemon = true }.start()
            val previous = Thread.getDefaultUncaughtExceptionHandler()
            Thread.setDefaultUncaughtExceptionHandler { thread, error ->
                crash("Uncaught on ${thread.name}", error)
                previous?.uncaughtException(thread, error)
            }
            i(TAG, "log started: ${BuildConfig.VERSION_NAME} (${BuildConfig.VERSION_CODE}), " +
                "${Build.MANUFACTURER} ${Build.MODEL}, Android ${Build.VERSION.RELEASE} (SDK ${Build.VERSION.SDK_INT}), " +
                "network: ${network(context)}")
            watchNetwork(context)
        }
    }

    /** VPN switches and handovers are the usual reason a request «disappears»: their moments belong in the log. */
    private fun watchNetwork(context: Context) {
        try {
            val cm = context.getSystemService(Context.CONNECTIVITY_SERVICE) as ConnectivityManager
            cm.registerDefaultNetworkCallback(object : ConnectivityManager.NetworkCallback() {
                override fun onAvailable(network: Network) {
                    i(TAG, "network up: ${network(context)}")
                }

                override fun onLost(network: Network) {
                    i(TAG, "network lost")
                }

                override fun onCapabilitiesChanged(network: Network, caps: NetworkCapabilities) {
                    val now = describe(caps)
                    if (now != lastNetwork) {
                        lastNetwork = now
                        i(TAG, "network: $now")
                    }
                }
            })
        } catch (e: Exception) {
            w(TAG, "network callback unavailable: ${e.message}")
        }
    }

    private fun network(context: Context): String = try {
        val cm = context.getSystemService(Context.CONNECTIVITY_SERVICE) as ConnectivityManager
        describe(cm.getNetworkCapabilities(cm.activeNetwork))
    } catch (e: Exception) {
        "?"
    }

    private fun describe(caps: NetworkCapabilities?): String {
        if (caps == null) return "no network"
        val transport = when {
            caps.hasTransport(NetworkCapabilities.TRANSPORT_VPN) -> "VPN"
            caps.hasTransport(NetworkCapabilities.TRANSPORT_WIFI) -> "Wi-Fi"
            caps.hasTransport(NetworkCapabilities.TRANSPORT_CELLULAR) -> "mobile"
            caps.hasTransport(NetworkCapabilities.TRANSPORT_ETHERNET) -> "ethernet"
            else -> "other"
        }
        val metered = if (caps.hasCapability(NetworkCapabilities.NET_CAPABILITY_NOT_METERED)) "unmetered" else "metered"
        val validated = if (caps.hasCapability(NetworkCapabilities.NET_CAPABILITY_VALIDATED)) "validated" else "not validated"
        return "$transport, $metered, $validated"
    }

    @JvmStatic
    fun d(tag: String, msg: String) = write("D", tag, msg, null)

    @JvmStatic
    fun i(tag: String, msg: String) = write("I", tag, msg, null)

    @JvmStatic
    fun w(tag: String, msg: String, tr: Throwable? = null) = write("W", tag, msg, tr)

    @JvmStatic
    fun e(tag: String, msg: String, tr: Throwable? = null) = write("E", tag, msg, tr)

    private fun write(level: String, tag: String, msg: String, tr: Throwable?) {
        when (level) {
            "D" -> Log.d(tag, msg, tr)
            "I" -> Log.i(tag, msg, tr)
            "W" -> Log.w(tag, msg, tr)
            else -> Log.e(tag, msg, tr)
        }
        if (dir == null) return
        val line = record(level, tag, msg, tr)
        if (!queue.offer(line)) {
            queue.poll()
            queue.offer(line)
        }
        // An error is worth a send now, not in a day: at most one ask per two minutes.
        if (level == "W" || level == "E") uploadSoon("$tag: ${msg.take(120)}")
    }

    /** Asks the worker for an upload soon; the burst of an offline spell becomes one run. */
    @JvmStatic
    fun uploadSoon(reason: String) {
        val context = app ?: return
        val now = System.currentTimeMillis()
        if (now - lastUploadAsk < 120_000) return
        lastUploadAsk = now
        i(TAG, "upload asked: $reason")
        HubLogWorker.requestUpload(context)
    }

    private fun record(level: String, tag: String, msg: String, tr: Throwable?): String {
        val obj = JSONObject()
            .put("ts", iso(System.currentTimeMillis()))
            .put("level", level)
            .put("tag", tag)
            .put("msg", msg.take(MAX_MSG))
        if (tr != null) obj.put("stack", Log.getStackTraceString(tr).take(MAX_STACK))
        return obj.toString()
    }

    /** The writer thread: one append per line, so a crash keeps at most the queued tail. */
    private fun drain() {
        while (true) {
            val line = queue.take()
            val folder = dir ?: continue
            try {
                File(folder, name(System.currentTimeMillis())).appendText(line + "\n")
            } catch (e: Exception) {
                // storage full: the next line tries again
            }
        }
    }

    /** Uncaught exceptions are written at once, not queued: the process is about to die. */
    private fun crash(msg: String, error: Throwable) {
        val folder = dir ?: return
        try {
            File(folder, name(System.currentTimeMillis())).appendText(record("E", "Crash", msg, error) + "\n")
        } catch (e: Exception) {
            Log.e(TAG, "cannot write the crash", e)
        }
    }

    private fun name(ms: Long): String = synchronized(day) { "homemusic-${day.format(Date(ms))}.log" }

    private fun iso(ms: Long): String =
        SimpleDateFormat("yyyy-MM-dd'T'HH:mm:ss.SSSXXX", Locale.US).format(Date(ms))

    private fun prune(folder: File) {
        val edge = System.currentTimeMillis() - KEEP_MS
        val edit = prefs?.edit() ?: return
        folder.listFiles()?.forEach { file ->
            if (file.lastModified() < edge) {
                file.delete()
                edit.remove(SENT_PREFIX + file.name)
            }
        }
        edit.apply()
    }

    /** The unsent tail of every log file, at most [maxBytes] and [maxLines] together; empty when all is sent. */
    @JvmStatic
    fun batches(maxBytes: Int = 512 * 1024, maxLines: Int = 2000): List<Batch> {
        val folder = dir ?: return emptyList()
        val store = prefs ?: return emptyList()
        var left = maxBytes
        var linesLeft = maxLines
        val out = ArrayList<Batch>()
        val files = folder.listFiles { f -> f.name.endsWith(".log") }?.sortedBy { it.name } ?: return emptyList()
        for (file in files) {
            if (left <= 0 || linesLeft <= 0) break
            val from = store.getLong(SENT_PREFIX + file.name, 0L).coerceAtMost(file.length())
            if (from >= file.length()) continue
            val take = minOf(left.toLong(), file.length() - from).toInt()
            val text = try {
                RandomAccessFile(file, "r").use { raf ->
                    raf.seek(from)
                    val buf = ByteArray(take)
                    raf.readFully(buf)
                    String(buf, Charsets.UTF_8)
                }
            } catch (e: Exception) {
                continue
            }
            // only whole lines: a half-written tail waits for the next run
            val cut = lastCut(text, linesLeft)
            if (cut <= 0) continue
            val chunk = text.substring(0, cut)
            out += Batch(file.name, from + chunk.toByteArray(Charsets.UTF_8).size, chunk)
            left -= chunk.toByteArray(Charsets.UTF_8).size
            linesLeft -= chunk.count { it == '\n' }
        }
        return out
    }

    /** The end of the last complete line within [maxLines] lines, 0 when there is none. */
    private fun lastCut(text: String, maxLines: Int): Int {
        var index = -1
        repeat(maxLines) {
            val next = text.indexOf('\n', index + 1)
            if (next < 0) return index + 1
            index = next
        }
        return index + 1
    }

    @JvmStatic
    fun markSent(name: String, end: Long) {
        // commit: a process killed right after the upload must not resend the same tail tomorrow
        prefs?.edit()?.putLong(SENT_PREFIX + name, end)?.commit()
    }
}
