import { api } from '../api/client';
import type { NdArtistOut, NdHomeOut } from '../api/types';
import { Icon, type IconName } from '../components/Icon';
import { WaveCard } from '../components/Wave';
import { WaveHero } from '../components/WaveHero';
import { ErrorState, SectionTitle, Spinner } from '../components/ui';
import { useDesktop } from '../lib/desktop';
import { useHubEvent } from '../lib/events';
import { useAsync } from '../lib/hooks';
import { Link } from '../lib/router';
import { profileName, useSession } from '../lib/session';
import { AlbumRow, ArtistRow } from './MediaLibrary';
import { MixCard } from './Mix';
import type { ReactNode } from 'react';

const trackCountFormat = new Intl.NumberFormat('ru-RU');
const trackCountPlural = new Intl.PluralRules('ru-RU');

export function LibraryCount({ value }: { value: number }) {
  const plural = trackCountPlural.select(value);
  return (
    <p className="mt-1 text-sm text-muted">
      <span className="font-semibold text-accent">{trackCountFormat.format(value)}</span>{' '}
      {plural === 'one' ? 'трек' : plural === 'few' ? 'трека' : 'треков'}
    </p>
  );
}

export function HomeHeader({ title, badge, count, action }: { title: string; badge?: string; count?: number | null; action?: ReactNode }) {
  return (
    <header className="pt-safe flex flex-wrap items-start justify-between gap-x-4 px-4 pb-1 pt-4">
      <div>
        <h1 className="text-2xl font-bold">{title}{badge && <span className="ml-2 text-sm font-normal text-muted">{badge}</span>}</h1>
        {count != null && <LibraryCount value={count} />}
      </div>
      {action}
    </header>
  );
}

/** «Главная» of the PWA in a plain browser (`STANDALONE`), like the app's: «Микс дня», «Моя волна», shortcuts to
 * the library, «Радиостанции» (a wave by a library artist, liked ones first) and rows of albums Navidrome knows the
 * user plays. Inside the app this is its native home screen. */
export function HomePage() {
  const { me } = useSession();
  const res = useAsync((s) => api.ndHome(s), []);
  useHubEvent('library', () => res.reload(true));
  const d = res.data;
  const desktop = useDesktop();

  return <HomeView title={`${greeting()}, ${profileName(me)}`} data={d} loading={res.loading} error={res.error}
    reload={() => res.reload()} primary={desktop ? <><WaveHero /><MixCard /></> : <><MixCard /><WaveCard /></>} />;
}

export function HomeView({ title, badge, data: d, loading, error, reload, primary, action, onRadio }: {
  title: string; badge?: string; data?: NdHomeOut; loading: boolean; error?: string | null; reload: () => void;
  primary: ReactNode; action?: ReactNode; onRadio?: (artist: NdArtistOut) => void;
}) {
  return (
    <div className="pb-4">
      <HomeHeader title={title} badge={badge} count={d?.track_count} action={action} />
      {primary}
      <div className="grid grid-cols-2 gap-2 px-4 pt-3">
        <Shortcut to="/liked" icon="heart" title="Понравившиеся" />
        {onRadio ? <Shortcut to="/search" icon="search" title="Поиск" /> : <Shortcut to="/playlists" icon="playlist" title="Плейлисты" />}
        <Shortcut to="/artists" icon="user" title="Исполнители" />
        <Shortcut to="/lib/albums" icon="disc" title="Все альбомы" />
      </div>

      {loading ? (
        <div className="flex justify-center py-10">
          <Spinner className="text-accent" />
        </div>
      ) : error ? (
        <ErrorState text={error} onRetry={reload} />
      ) : d ? (
        <>
          {d.radio.length > 0 && (
            <section aria-label="Радиостанции">
              <SectionTitle right={<Link to="/artists" className="text-sm text-muted hover:text-fg">Все</Link>}>Радиостанции</SectionTitle>
              <ArtistRow artists={d.radio} rowKey="home:radio" radio onRadio={onRadio} />
            </section>
          )}
          <AlbumRow title="Недавно слушали" albums={d.recent} rowKey="home:recent" />
          <AlbumRow title="Часто слушаете" albums={d.frequent} rowKey="home:frequent" />
          <AlbumRow title="Понравившиеся альбомы" albums={d.starred} rowKey="home:starred" more="/liked" />
          <AlbumRow title="Новое в библиотеке" albums={d.newest} rowKey="home:newest" more="/lib/albums" />
        </>
      ) : null}
    </div>
  );
}

function greeting(): string {
  const h = new Date().getHours();
  return h < 5 ? 'Доброй ночи' : h < 12 ? 'Доброе утро' : h < 18 ? 'Добрый день' : 'Добрый вечер';
}

function Shortcut({ to, icon, title }: { to: string; icon: IconName; title: string }) {
  return (
    <Link to={to} className="flex min-h-14 items-center gap-2.5 rounded-lg bg-raised px-3 py-2 text-sm font-semibold transition hover:bg-hover">
      <Icon name={icon} size={20} className="shrink-0 text-accent" />
      <span className="truncate">{title}</span>
    </Link>
  );
}
