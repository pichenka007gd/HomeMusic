package com.eddyizm.tempus.homemusic

import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

class MusicLinksTest {
    @Test fun shareDomainsAndRoutes() {
        for (path in listOf("music.pichenka007gd.ru/t/abc", "hub.pichenka007gd.ru/share/abc", "youtu.be/video",
                "open.spotify.com/track/1", "music.yandex.ru/album/1/track/2", "soundcloud.com/user/song")) {
            assertTrue(MusicLinks.supported("https://$path"))
        }
        for (path in listOf("music.pichenka007gd.ru/app/latest.apk", "hub.pichenka007gd.ru/rest/stream",
                "music.pichenka007gd.ru/t/a%2Fb", "youtu.be.evil.test/x", "user@youtu.be/x")) {
            assertFalse(MusicLinks.supported("https://$path"))
        }
    }
}
