package com.eddyizm.tempus.homemusic

import android.content.Context
import okhttp3.Call
import okhttp3.Request
import java.util.concurrent.TimeUnit

/**
 * Listens to the Hub's server-sent events (`GET /api/events`) while the app is open, so
 * offline playlists and assistant notifications update without waiting for the next 15-minute poll.
 * Download, assistant and library events trigger a debounced [HubNotifier.check].
 */
object HubEvents {
    private const val TAG = "HubEvents"
    private const val DEBOUNCE_MS = 3000L

    @Volatile private var running = false
    @Volatile private var call: Call? = null
    private var thread: Thread? = null
    private var appContext: Context? = null

    private val sseClient by lazy {
        HubClient.http.newBuilder().readTimeout(70, TimeUnit.SECONDS).build()
    }

    private val checkRunnable = Runnable {
        val context = appContext ?: return@Runnable
        HomeMusic.io.execute {
            try {
                HubNotifier.check(context)
            } catch (e: Exception) {
                HubLog.w(TAG, "Check after event failed", e)
            }
        }
    }

    @JvmStatic
    @Synchronized
    fun start(context: Context) {
        appContext = context.applicationContext
        if (running) return
        running = true
        thread = Thread({ loop() }, "HubEvents").apply { isDaemon = true; start() }
    }

    @JvmStatic
    @Synchronized
    fun stop() {
        running = false
        call?.cancel()
        call = null
        thread?.interrupt()
        thread = null
    }

    private fun loop() {
        var backoff = 5_000L
        while (running) {
            try {
                HubClient.ensureSession()
                val base = HubClient.baseUrl()
                val request = Request.Builder().url("$base/api/events").header("Accept", "text/event-stream").build()
                val c = sseClient.newCall(request)
                call = c
                c.execute().use { response ->
                    if (!response.isSuccessful) throw HubClient.error(response)
                    backoff = 5_000L
                    HubLog.d(TAG, "Listening to $base/api/events")
                    // Something may have finished while we were not listening.
                    scheduleCheck()
                    val source = response.body?.source() ?: return@use
                    var event = "message"
                    while (running) {
                        val line = source.readUtf8Line() ?: break
                        when {
                            line.isEmpty() -> event = "message"
                            line.startsWith("event:") -> event = line.substring(6).trim()
                            line.startsWith("data:") -> when (event) {
                                "download" -> {
                                    // the server is fetching a track from a peer: show its progress in the strip
                                    // instead of leaving the screen silent until the file is ready
                                    serverDownload(line.substring(5).trim())
                                    scheduleCheck()
                                }
                                "assistant", "library" -> {
                                    HubLog.d(TAG, "Event: $event")
                                    if (event == "library") {
                                        HomeLibrary.libraryChanged()
                                        // a like made on another device (the site, the player) reaches the hearts here
                                        HubPlays.refreshFavorites(force = true)
                                    }
                                    scheduleCheck()
                                }
                                "app-logs" -> {
                                    HubLog.i(TAG, "Event: app-logs, sending the log now")
                                    appContext?.let { HubLogWorker.requestUpload(it, immediate = true) }
                                }
                            }
                        }
                    }
                }
            } catch (e: Exception) {
                if (!running) break
                HubLog.d(TAG, "Event stream dropped: ${e.message}")
                // the address may have changed under us; the session cookie is still good
                HubClient.forgetAddress()
            }
            if (!running) break
            try {
                Thread.sleep(backoff)
            } catch (e: InterruptedException) {
                break
            }
            backoff = (backoff * 2).coerceAtMost(60_000L)
        }
    }

    // The Hub's running downloads shown in the strip: item id -> (label, percent).
    private val serverJobs = HashMap<String, Pair<String, Int>>()

    /** A Hub download event: "Загрузка на сервер: artist — title" with its percent until the file is ready. */
    private fun serverDownload(json: String) {
        try {
            val o = org.json.JSONObject(json)
            val id = o.optString("id").takeIf { it.isNotBlank() } ?: "hub"
            val title = o.optString("title")
            val artist = o.optString("artist")
            val name = if (artist.isBlank()) title else "$artist — $title"
            val progress = o.optDouble("progress", -1.0)
            val percent = if (progress.isNaN() || progress < 0) -1 else (progress * 100).toInt().coerceIn(0, 100)
            val shown = synchronized(serverJobs) {
                when (o.optString("status")) {
                    "queued", "searching", "downloading", "tagging", "importing", "replacing" ->
                        serverJobs[id] = "Загрузка на сервер: $name" to percent
                    "done", "failed", "cancelled", "needs_review" -> serverJobs.remove(id)
                }
                serverJobs.values.lastOrNull()
            }
            if (shown == null) HomeStatus.serverDownloadDone()
            else HomeStatus.onServerDownload(shown.first, shown.second)
        } catch (e: Exception) {
            HubLog.w(TAG, "bad download event", e)
        }
    }

    private fun scheduleCheck() {
        HomeMusic.main.removeCallbacks(checkRunnable)
        HomeMusic.main.postDelayed(checkRunnable, DEBOUNCE_MS)
    }
}
