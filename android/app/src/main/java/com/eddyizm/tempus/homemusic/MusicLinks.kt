package com.eddyizm.tempus.homemusic

import android.content.Intent
import android.net.Uri
import android.widget.Toast
import androidx.media3.common.util.UnstableApi
import com.eddyizm.tempus.App
import com.eddyizm.tempus.BuildConfig
import com.eddyizm.tempus.R
import com.eddyizm.tempus.repository.DownloadRepository
import com.eddyizm.tempus.service.MediaManager
import com.eddyizm.tempus.ui.activity.MainActivity
import com.eddyizm.tempus.util.DownloadRepair
import com.google.gson.JsonParser
import okhttp3.HttpUrl.Companion.toHttpUrlOrNull
import okhttp3.Request
import okhttp3.RequestBody.Companion.toRequestBody
import okhttp3.MediaType.Companion.toMediaType
import org.json.JSONObject

@androidx.annotation.OptIn(UnstableApi::class)
object MusicLinks {
    private val external = setOf("youtube.com", "www.youtube.com", "m.youtube.com", "music.youtube.com", "youtu.be",
        "open.spotify.com", "spotify.link", "spotify.app.link", "soundcloud.com", "www.soundcloud.com", "m.soundcloud.com",
        "on.soundcloud.com", "music.yandex.ru", "music.yandex.com", "music.yandex.kz", "music.yandex.by")
    private val idPattern = Regex("[a-zA-Z0-9_-]{1,61}")
    private var pending: String? = null
    private var sequence = 0

    fun supported(raw: String): Boolean {
        if (raw.length > 2048) return false
        val url = raw.toHttpUrlOrNull() ?: return false
        if (url.username.isNotEmpty() || url.password.isNotEmpty() || url.port !in setOf(80, 443)) return false
        val parts = url.pathSegments
        return when (url.host) {
            "music.pichenka007gd.ru" -> parts.size == 2 && parts[0] == "t" && idPattern.matches(parts[1])
            "hub.pichenka007gd.ru" -> parts.size == 2 && parts[0] == "share" && idPattern.matches(parts[1])
            else -> url.host in external && url.encodedPath != "/"
        }
    }

    fun accept(activity: MainActivity, intent: Intent): Boolean {
        val raw = intent.dataString ?: return false
        if (intent.action != Intent.ACTION_VIEW || !supported(raw)) return false
        intent.data = null
        pending = raw
        if (DownloadRepair.isUserAuthenticated() && activity.lifecycle.currentState.isAtLeast(androidx.lifecycle.Lifecycle.State.STARTED)) consume(activity)
        return true
    }

    fun consume(activity: MainActivity) {
        val raw = pending ?: return
        if (activity.mediaBrowserListenableFuture == null) return
        pending = null
        val token = ++sequence
        val account = CatalogFavorites.currentAccount()
        val uri = Uri.parse(raw)
        if (uri.host in setOf("music.pichenka007gd.ru", "hub.pichenka007gd.ru") && !LocalServers.same(HubConfig.remoteUrl(), BuildConfig.HUB_URL)) {
            Toast.makeText(activity, "Ссылка относится к другому серверу", Toast.LENGTH_LONG).show()
            return
        }
        HomeMusic.io.execute {
            var query: String? = null
            val result = runCatching {
                val id = if (uri.host == "music.pichenka007gd.ru") uri.lastPathSegment else {
                    val body = JSONObject().put("url", raw).toString().toRequestBody("application/json".toMediaType())
                    val reply = HubClient.call({ Request.Builder().url("$it/api/nd/resolve-link").post(body).build() }) {
                        JsonParser.parseString(it.body!!.string()).asJsonObject
                    }
                    query = reply["query"]?.asString
                    reply["id"]?.asString
                }
                if (id == null || !idPattern.matches(id)) return@runCatching null
                DownloadRepository().getDownload(id)?.takeIf { it.downloadState == 1 } ?:
                    App.getSubsonicClientInstance(false).browsingClient.getSong(id).execute().body()?.subsonicResponse?.song?.takeIf { it.id == id }
            }
            HomeMusic.main.post {
                if (token != sequence || account != CatalogFavorites.currentAccount() || activity.isDestroyed || activity.isFinishing) return@post
                val song = result.getOrNull()
                when {
                    song != null -> {
                        MediaManager.startQueue(activity.mediaBrowserListenableFuture, listOf(song), 0, "share")
                        activity.expandBottomSheet()
                    }
                    !query.isNullOrBlank() -> HubNavigator.open(activity, "/search?q=${Uri.encode(query)}")
                    else -> Toast.makeText(activity, R.string.asset_link_error_song, Toast.LENGTH_LONG).show()
                }
            }
        }
    }
}
