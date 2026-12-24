package com.eddyizm.tempus.homemusic

import android.os.SystemClock
import android.view.View
import com.eddyizm.tempus.ui.activity.MainActivity
import java.lang.ref.WeakReference
import java.util.Locale

/**
 * The small green strip above the content: a downloaded update, a track download, the server sync. One strip shows
 * the most important running job; it is part of the layout, so it pushes the screen down instead of covering it.
 * The name scrolls in its window, the numbers on the right stay put.
 */
object HomeStatus {
    private const val UPDATE = "update"
    private const val DOWNLOAD = "download"
    private const val SYNC = "sync"
    private const val SERVER = "server"

    private class Item(
        val key: String, val priority: Int, val label: String, val done: Long, val total: Long, val speed: Long,
        val at: Long, val percent: Int, val indeterminate: Boolean,
        /** What the strip has already shown: the numbers never go backwards within one job. */
        @Volatile var shown: Long,
    )

    private val items = HashMap<String, Item>()

    @Volatile private var activity: WeakReference<MainActivity>? = null
    @Volatile private var ticking = false

    @JvmStatic
    fun attach(activity: MainActivity) {
        this.activity = WeakReference(activity)
        render()
    }

    /** The screen is gone; a new one attaches itself on start. */
    @JvmStatic
    fun detach() {
        activity = null
    }

    /** The APK is coming down: [speed] is bytes per second, [total] is 0 when the size is unknown. */
    @JvmStatic
    fun onUpdate(done: Long, total: Long, speed: Long) {
        show(UPDATE, 3, "Скачиваю обновление", done, total, speed, percentOf(done, total), total <= 0)
    }

    @JvmStatic
    fun updateDone() = hide(UPDATE)

    /** A track download: [percent] is Media3's, -1 when unknown; [speed] is bytes per second. */
    @JvmStatic
    fun onDownload(title: String?, percent: Float, done: Long, total: Long, speed: Float) {
        val name = title?.takeIf { it.isNotBlank() } ?: "трек"
        val known = percent >= 0 && total > 0
        show(DOWNLOAD, 2, "Скачиваю: $name", done, total, speed.toLong(),
            if (known) percent.toInt() else -1, !known)
    }

    @JvmStatic
    fun downloadIdle() = hide(DOWNLOAD)

    /** The Hub is fetching a track the user picked from a peer: it starts playing once the server has the file. */
    @JvmStatic
    fun onServerDownload(label: String, percent: Int) {
        show(SERVER, 2, label, 0, 0, 0, percent.coerceIn(0, 100), percent < 0)
    }

    @JvmStatic
    fun serverDownloadDone() = hide(SERVER)

    /** Waiting for the Hub: likes, the log, finished downloads. */
    @JvmStatic
    fun onSync(what: String = "") {
        val tail = what.takeIf { it.isNotBlank() }?.let { " · $it" } ?: ""
        show(SYNC, 1, "Синхронизация с сервером$tail", -1, 0, 0, -1, true)
    }

    @JvmStatic
    fun syncDone() = hide(SYNC)

    private fun show(key: String, priority: Int, label: String, done: Long, total: Long, speed: Long,
                     percent: Int, indeterminate: Boolean) {
        synchronized(items) {
            val previous = items[key]
            // a new job (another batch, a new track, a new APK) starts from its own numbers; the same job only grows
            val fresh = previous == null || previous.label != label || previous.total != total
            val shown = if (fresh) done else maxOf(previous!!.shown, done)
            items[key] = Item(key, priority, label, done, total, speed, SystemClock.elapsedRealtime(), percent,
                indeterminate, shown)
        }
        render()
    }

    private fun hide(key: String) {
        synchronized(items) { items.remove(key) }
        render()
    }

    private fun render() {
        HomeMusic.main.post {
            val activity = activity?.get() ?: return@post
            val bind = activity.bind ?: return@post
            val strip = bind.homemusicStatusBar
            val top = synchronized(items) { items.values.maxByOrNull { it.priority } }
            if (top == null) {
                strip.root.visibility = View.GONE
                return@post
            }
            strip.root.visibility = View.VISIBLE
            val label = strip.homemusicStatusText
            if (label.text?.toString() != top.label) {
                label.text = top.label
                label.isSelected = false
                label.post { label.isSelected = true }
            }
            // Between real samples the numbers keep moving: speed is the slope, so the size is extrapolated.
            val now = SystemClock.elapsedRealtime()
            val moving = top.speed > 0 && top.at > 0 && now - top.at < 30_000
            val limit = if (top.total > 0) top.total else Long.MAX_VALUE
            // never below what is already on screen: a fresh sample that lags behind the extrapolation waits for the
            // real bytes to catch up instead of making the percent jump backwards
            val target = if (moving) top.done + top.speed * (now - top.at) / 1000 else top.done
            val done = maxOf(top.shown, target).coerceAtMost(limit)
            top.shown = done
            // the Hub's download only knows its percent: show it when there are no bytes to count
            val metrics = if (top.total > 0) details(done, top.total, top.speed)
                else if (top.percent >= 0) "${top.percent.coerceIn(0, 100)}%" else ""
            strip.homemusicStatusMetrics.text = metrics
            strip.homemusicStatusMetrics.visibility = if (metrics.isBlank()) View.GONE else View.VISIBLE
            val bar = strip.homemusicStatusProgress
            bar.isIndeterminate = top.indeterminate
            if (!top.indeterminate) {
                val percent = if (top.total > 0) (done * 100 / top.total).toInt() else top.percent
                bar.progress = percent.coerceIn(0, 100)
            }
            if (moving && !ticking) {
                ticking = true
                HomeMusic.main.postDelayed({ ticking = false; render() }, 200)
            }
        }
    }

    private fun percentOf(done: Long, total: Long): Int = if (total > 0) ((done * 100) / total).toInt() else -1

    /** «45% · 2,1 МБ/с · 7,2/15,0 МБ» — only the parts that are known. */
    private fun details(done: Long, total: Long, speed: Long): String {
        val parts = ArrayList<String>(3)
        if (total > 0) parts += "${done * 100 / total}%"
        if (speed > 0) parts += "${size(speed)}/с"
        if (total > 0) parts += "${size(done)}/${size(total)}"
        return parts.joinToString(" · ")
    }

    private fun size(bytes: Long): String = when {
        bytes >= 1_000_000_000L -> String.format(Locale.US, "%.2f ГБ", bytes / 1_000_000_000.0)
        bytes >= 1_000_000L -> String.format(Locale.US, "%.1f МБ", bytes / 1_000_000.0)
        bytes >= 1_000L -> String.format(Locale.US, "%.0f КБ", bytes / 1_000.0)
        else -> "$bytes Б"
    }
}
