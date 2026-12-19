package com.eddyizm.tempus.homemusic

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

    private class Item(val priority: Int, val label: String, val metrics: String, val percent: Int, val indeterminate: Boolean)

    private val items = HashMap<String, Item>()

    @Volatile private var activity: WeakReference<MainActivity>? = null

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
        show(UPDATE, 3, "Скачиваю обновление", details(done, total, speed), percentOf(done, total), total <= 0)
    }

    @JvmStatic
    fun updateDone() = hide(UPDATE)

    /** A track download: [percent] is Media3's, -1 when unknown; [speed] is bytes per second. */
    @JvmStatic
    fun onDownload(title: String?, percent: Float, done: Long, total: Long, speed: Float) {
        val name = title?.takeIf { it.isNotBlank() } ?: "трек"
        val known = percent >= 0 && total > 0
        show(DOWNLOAD, 2, "Скачиваю: $name", details(done, total, speed.toLong()),
            if (known) percent.toInt() else -1, !known)
    }

    @JvmStatic
    fun downloadIdle() = hide(DOWNLOAD)

    /** Waiting for the Hub: likes, the log, finished downloads. */
    @JvmStatic
    fun onSync(what: String = "") {
        val tail = what.takeIf { it.isNotBlank() }?.let { " · $it" } ?: ""
        show(SYNC, 1, "Синхронизация с сервером$tail", "", -1, true)
    }

    @JvmStatic
    fun syncDone() = hide(SYNC)

    private fun show(key: String, priority: Int, label: String, metrics: String, percent: Int, indeterminate: Boolean) {
        synchronized(items) { items[key] = Item(priority, label, metrics, percent, indeterminate) }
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
            strip.homemusicStatusMetrics.text = top.metrics
            strip.homemusicStatusMetrics.visibility = if (top.metrics.isBlank()) View.GONE else View.VISIBLE
            val bar = strip.homemusicStatusProgress
            bar.isIndeterminate = top.indeterminate
            if (!top.indeterminate) bar.progress = top.percent.coerceIn(0, 100)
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
