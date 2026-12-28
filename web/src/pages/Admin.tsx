import type { ReactNode } from 'react';
import { api } from '../api/client';
import type { AdminUserOut } from '../api/types';
import { Icon } from '../components/Icon';
import { Empty, ErrorState, IconButton, PageHeader, SectionTitle, SkeletonRows, cx } from '../components/ui';
import { fmtUsd, fmtWhen, parseTime, plural } from '../lib/format';
import { useAsync } from '../lib/hooks';
import { Link } from '../lib/router';
import { EMBEDDED } from '../lib/embedded';

export function AdminPage() {
  const users = useAsync((s) => api.adminUsers(s), []);
  const d = users.data;

  return (
    <div className="pb-6">
      {/* in the app the page is opened from its settings: the system back leaves it */}
      <PageHeader title="Пользователи" back={EMBEDDED ? undefined : '/more'} right={<IconButton icon="refresh" label="Обновить" onClick={() => users.reload(true)} />} />

      <ul className="mx-4 mb-3 overflow-hidden rounded-xl bg-surface">
        <InsightLink to="/admin/insights" icon="history" title="Аналитика пользователей" sub="прослушивания, миксы, волна по пользователям" />
        <InsightLink to="/admin/taste" icon="heart" title="Веса песен у всех" sub="песни × пользователи по профилю вкуса" />
      </ul>

      {d && (
        <div className="grid grid-cols-3 gap-2 px-4 pb-2">
          <Tile label="ИИ за 30 дней" value={fmtUsd(d.ai_cost_30d_usd)} />
          <Tile label="ИИ всего" value={fmtUsd(d.ai_cost_usd)} />
          <Tile label="Песен всего" value={String(d.library_tracks)} />
        </div>
      )}

      <SectionTitle>Пользователи</SectionTitle>
      {users.loading ? (
        <SkeletonRows n={3} />
      ) : users.error ? (
        <ErrorState text={users.error} onRetry={() => users.reload()} />
      ) : !d?.users.length ? (
        <Empty icon="user" title="Пользователей нет" />
      ) : (
        <ul className="space-y-2 px-4">
          {d.users.map((u) => (
            <li key={u.username}>
              <UserCard u={u} />
            </li>
          ))}
        </ul>
      )}
    </div>
  );
}

function InsightLink({ to, icon, title, sub }: { to: string; icon: 'history' | 'heart'; title: string; sub: string }) {
  return (
    <li className="border-b border-line/60 last:border-0">
      <Link to={to} className="flex min-h-14 items-center gap-3 px-4 py-2 hover:bg-fg/5">
        <Icon name={icon} size={20} className="shrink-0 text-accent" />
        <span className="min-w-0 flex-1">
          <span className="block font-semibold">{title}</span>
          <span className="block truncate text-xs text-muted">{sub}</span>
        </span>
        <Icon name="chevron" size={18} className="shrink-0 text-dim" />
      </Link>
    </li>
  );
}

function Tile({ label, value }: { label: string; value: string }) {
  return (
    <div className="min-w-0 rounded-xl bg-surface px-3 py-2.5">
      <div className="truncate text-lg font-bold">{value}</div>
      <div className="truncate text-[11px] text-muted">{label}</div>
    </div>
  );
}

/** The latest of the Hub's and the player's last activity. */
export function lastActivity(u: AdminUserOut): string | null {
  const times = [u.last_seen_at, u.player_seen_at].filter((t): t is string => !!t);
  if (!times.length) return null;
  return times.reduce((a, b) => (parseTime(a) > parseTime(b) ? a : b));
}

export function UserBadges({ u }: { u: AdminUserOut }) {
  const badges: ReactNode[] = [];
  if (u.is_admin) badges.push(<Badge key="a">Админ</Badge>);
  if (u.google_email) badges.push(<Badge key="g">Google</Badge>);
  if (u.email) badges.push(<Badge key="e">почта</Badge>);
  if (!u.in_hub) badges.push(<Badge key="p">только плеер</Badge>);
  return <>{badges}</>;
}

function Badge({ children }: { children: ReactNode }) {
  return <span className="shrink-0 rounded-full bg-raised px-2 py-0.5 text-[11px] font-semibold text-muted">{children}</span>;
}

function UserCard({ u }: { u: AdminUserOut }) {
  const seen = lastActivity(u);
  const body = (
    <>
      <div className="flex items-center gap-3">
        <span className="flex h-10 w-10 shrink-0 items-center justify-center rounded-full bg-accent font-bold uppercase text-on-accent">{u.username.slice(0, 1)}</span>
        <span className="min-w-0 flex-1">
          <span className="flex items-center gap-1.5">
            <span className="truncate font-semibold">{u.username}</span>
            <UserBadges u={u} />
          </span>
          <span className="block truncate text-xs text-muted">
            {[u.name && u.name !== u.username ? u.name : null, seen ? `был(а) ${fmtWhen(seen)}` : 'ещё не заходил(а)'].filter(Boolean).join(' · ')}
          </span>
        </span>
        {u.id != null && <Icon name="chevron" size={18} className="shrink-0 text-dim" />}
      </div>
      {u.in_hub && (
        <div className="mt-3 grid grid-cols-3 gap-2 text-center">
          <Stat value={fmtUsd(u.ai_cost_usd)} label={`ИИ · ${u.ai_requests} ${plural(u.ai_requests, ['запрос', 'запроса', 'запросов'])}`} />
          <Stat value={String(u.downloads_done)} label={plural(u.downloads_done, ['песня скачана', 'песни скачано', 'песен скачано'])} />
          <Stat value={u.starred_songs == null ? '—' : String(u.starred_songs)} label="♥ понравилось" />
        </div>
      )}
    </>
  );
  const cls = 'block rounded-xl bg-surface p-3';
  return u.id != null ? (
    <Link to={`/admin/user/${u.id}`} className={cx(cls, 'hover:bg-fg/5')}>
      {body}
    </Link>
  ) : (
    <div className={cls}>{body}</div>
  );
}

export function Stat({ value, label }: { value: string; label: string }) {
  return (
    <div className="min-w-0 rounded-lg bg-raised px-1 py-2">
      <div className="truncate font-semibold">{value}</div>
      <div className="truncate text-[11px] text-muted">{label}</div>
    </div>
  );
}
