import { useEffect, useRef, useState, type FormEvent } from 'react';
import { errorMessage, request, withQuery } from '../api/client';
import type { GuestTrack, NdAlbumOut, NdArtistOut, NdArtistPageOut, NdHomeOut } from '../api/types';
import { Icon } from '../components/Icon';
import { MiniPlayer, PlayerSpacer } from '../components/MiniPlayer';
import { TabBar } from '../components/TabBar';
import { Button, Cover, ErrorState, Notice, PageHeader, Spinner } from '../components/ui';
import { WaveCardView } from '../components/Wave';
import { WaveHeroView } from '../components/WaveHero';
import { useDesktop } from '../lib/desktop';
import { useAsync } from '../lib/hooks';
import { bindGuestPlayback, listen, listenAll, toggle, useListen, type ListenTrack } from '../lib/listen';
import { Link, enc, matchPath } from '../lib/router';
import { HomeHeader, HomeView } from './Home';
import { AlbumRow, NdAlbumCard, NdArtistBubble } from './MediaLibrary';
import { PlayerPage } from './Player';

type Profile = { favorites: GuestTrack[] };
const audioUrl = (ref: string) => withQuery('/api/guest/audio', { ref, download: true });

function playable(track: GuestTrack): ListenTrack {
  const cover = track.ref.startsWith('nd:') ? `/api/guest/cover/mf-${enc(track.ref.slice(3))}` : null;
  return { ...track, guest: true, cover_url: cover ? `${cover}?size=500` : null, cover_small_url: cover };
}

export function GuestPage({ path }: { path: string }) {
  const desktop = useDesktop();
  const albumId = matchPath('/lib/album/:id', path)?.id;
  const songId = matchPath('/lib/song/:id', path)?.id;
  const song = useAsync((signal) => request<GuestTrack>('GET', `/api/guest/library/song/${enc(songId ?? '')}`, { signal }), [songId], !!songId);
  const artistId = matchPath('/lib/artist/:id', path)?.id;
  const tab = path === '/search' ? 'search' : path.startsWith('/lib') || path === '/artists' || path === '/liked' ? 'library' : 'home';
  const fullPlayer = path === '/player';
  const home = useAsync((signal) => request<NdHomeOut>('GET', '/api/guest/library/home', { signal }), [], tab === 'home' && !fullPlayer);
  const album = useAsync((signal) => request<{ album: NdAlbumOut; tracks: GuestTrack[] }>('GET',
    `/api/guest/library/album/${enc(albumId ?? '')}`, { signal }), [albumId], !!albumId);
  const artist = useAsync((signal) => request<NdArtistPageOut>('GET',
    `/api/guest/library/artist/${enc(artistId ?? '')}`, { signal }), [artistId], !!artistId);
  const profileRequest = useRef<Promise<Profile> | null>(null);
  const waveArtist = useRef<string | undefined>(undefined);
  const lastReport = useRef(Promise.resolve());
  const [profile, setProfile] = useState<Profile>();
  const [query, setQuery] = useState('');
  const [tracks, setTracks] = useState<GuestTrack[]>();
  const [busy, setBusy] = useState(false);
  const [waveBusy, setWaveBusy] = useState(false);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string>();
  const playing = useListen((s) => s.track?.guest ? s.track : null);
  const phase = useListen((s) => s.phase);
  const ownWave = useListen((s) => s.context === 'wave:guest' && !!s.track?.guest);

  useEffect(() => {
    let current = true;
    profileRequest.current ??= request<Profile>('POST', '/api/guest/profile');
    void profileRequest.current.then((value) => { if (current) setProfile(value); }, (err) => {
      if (current) setError(errorMessage(err));
    });
    return () => { current = false; };
  }, []);

  useEffect(() => bindGuestPlayback({
    report(kind, track, position_s, duration_s, wave) {
      const data = { ref: track.ref, title: track.title, artist: track.artist, kind, wave, position_s, duration_s };
      lastReport.current = lastReport.current.then(async () => {
        if (await profileRequest.current) await request('POST', '/api/guest/events', { json: data });
      }).catch((err) => setError(errorMessage(err)));
      return lastReport.current;
    },
    async refill() {
      try {
        await lastReport.current;
        return (await request<GuestTrack[]>('GET', withQuery('/api/guest/wave', { artist: waveArtist.current }))).map(playable);
      } catch (err) { setError(errorMessage(err)); return []; }
    },
  }), []);

  async function search(event: FormEvent) {
    event.preventDefault();
    if (busy || query.trim().length < 2) return;
    setBusy(true);
    setError(undefined);
    try {
      setTracks(await request<GuestTrack[]>('GET', withQuery('/api/guest/search', { q: query.trim() })));
    } catch (err) {
      setTracks(undefined);
      setError(errorMessage(err));
    } finally { setBusy(false); }
  }

  function select(list: GuestTrack[], index: number) {
    const queue = list.map(playable);
    listen(queue[index], queue, albumId ? 'album' : tab === 'search' ? 'search' : 'liked');
  }

  async function startWave(artist?: string) {
    if (!profile || waveBusy) return;
    setWaveBusy(true);
    setError(undefined);
    try {
      const list = await request<GuestTrack[]>('GET', withQuery('/api/guest/wave', { artist }));
      if (list.length) {
        waveArtist.current = artist;
        listenAll(list.map(playable), { context: artist ? 'wave:guest-radio' : 'wave:guest', shuffle: false });
      } else setError('В библиотеке пока не осталось треков для волны');
    } catch (err) { setError(errorMessage(err)); }
    finally { setWaveBusy(false); }
  }

  async function favorite(track: GuestTrack, liked: boolean) {
    if (!profile || saving) return;
    setSaving(true);
    setError(undefined);
    try {
      setProfile(await request<Profile>('PUT', '/api/guest/favorite', { json: { ref: track.ref, title: track.title, artist: track.artist, liked } }));
    } catch (err) { setError(errorMessage(err)); }
    finally { setSaving(false); }
  }

  const rows = songId && song.data ? [song.data] : tab === 'search' ? tracks : path === '/liked' ? profile?.favorites : albumId && !album.loading && !album.error ? album.data?.tracks : undefined;
  const login = (
    <div>
      <div className="flex flex-wrap items-center gap-x-2">
        <Link to="/login" className="flex min-h-11 items-center text-sm font-semibold text-accent">Войти или создать аккаунт</Link>
        <span className="text-xs text-muted">Гость</span>
      </div>
      <p className="text-xs text-muted">Войдите, чтобы открыть полное приложение</p>
    </div>
  );
  const liked = !!playing && (profile?.favorites.some((item) => item.ref === playing.ref) ?? false);
  const playerActions = playing ? { liked, likeDisabled: !profile || saving, onLike: () => void favorite(playing, !liked),
    downloadUrl: audioUrl(playing.ref), waveByTrack: () => void startWave(playing.artist) } : undefined;
  const wave = desktop ? <WaveHeroView active={ownWave} phase={phase} busy={waveBusy} disabled={!profile || waveBusy} cover={playing?.cover_small_url ?? null}
    onToggle={() => {
      if (!ownWave || phase === 'ended') void startWave();
      else toggle();
    }} /> : <WaveCardView active={ownWave && phase === 'playing'} busy={waveBusy}
      disabled={!profile || waveBusy} onClick={() => void startWave()} />;
  if (fullPlayer) return <main><PlayerPage guestActions={playerActions} />{error && <Notice kind="error">{error}</Notice>}</main>;
  return (
    <>
      <main className="mx-auto min-h-dvh max-w-2xl pb-[calc(var(--tabbar-h)+24px+env(safe-area-inset-bottom))]">
        {tab === 'home' ? <HomeView title="HomeMusic" badge="Demo" data={home.data} loading={home.loading} error={home.error}
          reload={() => home.reload()} action={login} onRadio={(item) => void startWave(item.name)}
          primary={wave} /> : tab === 'search' || path === '/liked' ?
          <HomeHeader title={tab === 'search' ? 'Поиск' : 'Понравившиеся'} action={login} /> : null}
        {songId && <><HomeHeader title="Трек" action={login} /><LibraryState loading={song.loading} error={song.error} retry={() => song.reload()} /></>}
        {path === '/library' && <>
          <HomeHeader title="Библиотека" action={login} />
          <div className="grid grid-cols-2 gap-2 px-4 pt-3">
            <Link to="/liked" className="flex min-h-14 items-center gap-2 rounded-lg bg-raised px-3"><Icon name="heart" />Понравившиеся</Link>
            <Link to="/artists" className="flex min-h-14 items-center gap-2 rounded-lg bg-raised px-3"><Icon name="user" />Исполнители</Link>
            <Link to="/lib/albums" className="flex min-h-14 items-center gap-2 rounded-lg bg-raised px-3"><Icon name="disc" />Все альбомы</Link>
          </div>
        </>}
        {path === '/artists' && <GuestArtists />}
        {path === '/lib/albums' && <GuestAlbums />}
        {albumId && <>
          <PageHeader title={album.data?.album.title ?? 'Альбом'} back="/lib/albums" />
          <LibraryState loading={album.loading} error={album.error} retry={() => album.reload()} />
          {rows && album.data && <div className="flex items-center gap-4 px-4 pb-3">
            <Cover src={album.data.album.cover_url} size={100} icon="disc" alt="" />
            <div><p>{album.data.album.artist}</p><Button icon="play" disabled={!rows.length} onClick={() => select(rows, 0)}>Слушать</Button></div>
          </div>}
        </>}
        {artistId && <>
          <PageHeader title={artist.data?.artist.name ?? 'Исполнитель'} back="/artists" />
          <LibraryState loading={artist.loading} error={artist.error} retry={() => artist.reload()} />
          {!artist.loading && !artist.error && artist.data && <>
            <div className="px-4"><Button icon="wave" disabled={!profile || waveBusy} onClick={() => void startWave(artist.data?.artist.name)}>Радио</Button></div>
            <AlbumRow title="Альбомы" albums={artist.data.albums} rowKey={`guest:artist:${artistId}`} />
          </>}
        </>}
        <div className="px-4">
          {tab === 'search' && <form onSubmit={search} className="my-4 flex gap-2">
            <input className="input min-w-0 flex-1" type="search" aria-label="Поиск треков" placeholder="Трек или исполнитель"
              value={query} onChange={(event) => setQuery(event.target.value)} maxLength={120} />
            <Button type="submit" busy={busy} disabled={query.trim().length < 2}>Найти</Button>
          </form>}
          {error && <Notice kind="error">{error}</Notice>}
          {rows?.length === 0 && <p role="status" className="py-4 text-sm text-muted">{
            path === '/liked' ? 'В избранном пока ничего нет' : 'Треки не найдены'
          }</p>}
          {rows && rows.length > 0 && <ul className="divide-y divide-line">
            {rows.map((track, index) => {
              const liked = profile?.favorites.some((item) => item.ref === track.ref) ?? false;
              return <li key={track.ref} className="flex items-center gap-2 py-1">
                <button type="button" className="min-h-11 min-w-0 flex-1 text-left" onClick={() => {
                  select(rows, index);
                }}>
                  <span className="block break-words font-semibold">{track.title}</span>
                  <span className="block break-words text-sm text-muted">{track.artist}</span>
                </button>
                <button type="button" className={`grid h-11 w-11 place-items-center ${liked ? 'text-accent' : 'text-muted'}`}
                  aria-label={`Избранное: ${track.title}`} aria-pressed={liked} disabled={!profile || saving}
                  onClick={() => void favorite(track, !liked)}><Icon name="heart" /></button>
                <a href={audioUrl(track.ref)} download aria-label={`Скачать «${track.title}»`}
                  className="grid h-11 w-11 place-items-center text-accent"><Icon name="download" /></a>
              </li>;
            })}
          </ul>}
        </div>
        <PlayerSpacer />
      </main>
      <MiniPlayer guestActions={playerActions} />
      <TabBar active={tab} last={{}} guest />
    </>
  );
}

function LibraryState({ loading, error, retry }: { loading: boolean; error?: string; retry: () => void }) {
  return loading ? <div className="flex justify-center py-8"><Spinner className="text-accent" /></div> :
    error ? <ErrorState text={error} onRetry={retry} /> : null;
}

function GuestArtists() {
  const res = useAsync((signal) => request<NdArtistOut[]>('GET', '/api/guest/library/artists', { signal }), []);
  return <>
    <PageHeader title="Исполнители" back="/library" />
    <LibraryState loading={res.loading} error={res.error} retry={() => res.reload()} />
    <div className="flex flex-wrap justify-center gap-3 px-4">{res.data?.map((artist) => <NdArtistBubble key={artist.id} artist={artist} />)}</div>
  </>;
}

function GuestAlbums() {
  const [offset, setOffset] = useState(0);
  const res = useAsync((signal) => request<NdAlbumOut[]>('GET', withQuery('/api/guest/library/albums', { offset }), { signal }), [offset]);
  return <>
    <PageHeader title="Все альбомы" back="/library" />
    <LibraryState loading={res.loading} error={res.error} retry={() => res.reload()} />
    {!res.loading && !res.error && <>
      <div className="grid grid-cols-2 gap-4 px-4 sm:grid-cols-4">{res.data?.map((album) => <NdAlbumCard key={album.id} album={album} />)}</div>
      <div className="mt-4 flex justify-between px-4">
        <Button disabled={offset === 0} onClick={() => setOffset(offset - 60)}>Назад</Button>
        <Button disabled={res.data?.length !== 60} onClick={() => setOffset(offset + 60)}>Далее</Button>
      </div>
    </>}
  </>;
}
