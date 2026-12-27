package com.eddyizm.tempus.homemusic

import com.eddyizm.tempus.database.AppDatabase
import com.eddyizm.tempus.repository.DownloadRepository
import com.eddyizm.tempus.subsonic.models.AlbumID3
import com.eddyizm.tempus.subsonic.models.ArtistID3
import com.eddyizm.tempus.subsonic.models.Child
import java.util.Locale

/**
 * Search over the files already on the phone (the download table): the answer is here before any request, so the
 * search works offline and the server's results only add to it.
 */
object LocalSearch {
    class Result(
        @JvmField val songs: List<Child>,
        @JvmField val albums: List<AlbumID3>,
        @JvmField val artists: List<ArtistID3>,
    )

    @JvmStatic
    fun search(query: String?): Result {
        val tokens = tokens(query)
        if (tokens.isEmpty()) return Result(emptyList(), emptyList(), emptyList())
        val downloads: List<Child> = DownloadRepository.currentDownloads(AppDatabase.getInstance().downloadDao().getAllSync())
        val songs = filter(downloads, tokens)
        val albums = songs.filter { !it.albumId.isNullOrBlank() }
            .groupBy { it.albumId!! }
            .map { (id, list) ->
                val first = list.first()
                AlbumID3(
                    id = id, name = first.album, artist = first.albumArtist ?: first.artist,
                    artistId = first.artistId, coverArtId = first.coverArtId, songCount = list.size,
                    duration = list.sumOf { it.duration ?: 0 }, year = first.year ?: 0,
                )
            }
        val artists = songs.filter { !it.artistId.isNullOrBlank() }
            .groupBy { it.artistId!! }
            .map { (id, list) ->
                val first = list.first()
                ArtistID3(
                    id = id, name = first.artist ?: first.albumArtist, coverArtId = first.coverArtId,
                    albumCount = list.mapNotNull { it.albumId }.distinct().size,
                )
            }
        return Result(songs, albums, artists)
    }

    /** The songs of [songs] that contain every word of [query] (case does not matter, Cyrillic too). */
    @JvmStatic
    fun filter(songs: List<Child>, query: String?): List<Child> = filter(songs, tokens(query))

    private fun filter(songs: List<Child>, tokens: List<String>): List<Child> {
        if (tokens.isEmpty()) return songs
        return songs.filter { song ->
            val hay = listOfNotNull(song.title, song.artist, song.album, song.albumArtist)
                .joinToString(" ").lowercase(Locale.ROOT)
            tokens.all { hay.contains(it) }
        }
    }

    private fun tokens(query: String?): List<String> =
        (query ?: "").trim().lowercase(Locale.ROOT).split(Regex("\\s+")).filter { it.isNotEmpty() }
}
