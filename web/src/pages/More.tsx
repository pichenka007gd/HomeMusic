import { useEffect, useState, type FormEvent, type ReactNode } from 'react';
import { api } from '../api/client';
import type { SoulseekStatusOut } from '../api/types';
import { STANDALONE } from '../lib/embedded';
import { profileName, useSession } from '../lib/session';
import { Icon, type IconName } from '../components/Icon';
import { GoogleLogin } from '../components/GoogleLogin';
import { Button, Field, IconButton, PageHeader, Spinner, cx } from '../components/ui';
import { useAsync } from '../lib/hooks';
import { notifyPermission, requestNotifyPermission, type NotifyPermission } from '../lib/notify';
import { Link } from '../lib/router';
import { setSmartEnabled, useSmartEnabled } from '../lib/smartShuffle';
import { attempt, confirmDialog, toast } from '../lib/ui';

interface InstallPromptEvent extends Event {
  prompt: () => Promise<void>;
  userChoice: Promise<{ outcome: 'accepted' | 'dismissed' }>;
}

// beforeinstallprompt fires early, possibly before this page mounts: keep it globally.
let deferredInstall: InstallPromptEvent | null = null;
window.addEventListener('beforeinstallprompt', (e) => {
  e.preventDefault();
  deferredInstall = e as InstallPromptEvent;
});

export function MorePage() {
  const { me, updateMe, logout } = useSession();
  const [draft, setDraft] = useState<string | null>(null);
  const [saving, setSaving] = useState(false);
  const [linkGoogle, setLinkGoogle] = useState(false);
  const auth = useAsync((signal) => api.authOptions(signal), [], STANDALONE && !me.google_email);
  const name = profileName(me);
  const [perm, setPerm] = useState<NotifyPermission>(notifyPermission);
  const [canInstall, setCanInstall] = useState(!!deferredInstall);
  const smart = useSmartEnabled();
  const standalone = window.matchMedia('(display-mode: standalone)').matches;

  useEffect(() => {
    const on = () => setCanInstall(!!deferredInstall);
    window.addEventListener('beforeinstallprompt', on);
    window.addEventListener('appinstalled', on);
    return () => {
      window.removeEventListener('beforeinstallprompt', on);
      window.removeEventListener('appinstalled', on);
    };
  }, []);

  const enableNotifications = async () => {
    const p = await requestNotifyPermission();
    setPerm(p);
    if (p === 'granted') toast('Уведомления включены', 'success');
    else if (p === 'denied') toast('Уведомления запрещены. Разрешите их в настройках сайта в браузере.', 'error');
  };

  const install = async () => {
    if (!deferredInstall) return;
    await deferredInstall.prompt();
    await deferredInstall.userChoice.catch(() => undefined);
    deferredInstall = null;
    setCanInstall(false);
  };

  const doLogout = async () => {
    if (await confirmDialog({ title: 'Выйти из аккаунта?', okLabel: 'Выйти' })) await logout();
  };

  async function saveName(event: FormEvent) {
    event.preventDefault();
    if (draft === null || saving) return;
    setSaving(true);
    const updated = await attempt(() => api.updateProfile(draft.trim() || null));
    setSaving(false);
    if (updated) {
      updateMe(updated);
      setDraft(null);
      toast('Ник сохранён', 'success');
    }
  }

  const permText: Record<NotifyPermission, string> = {
    granted: 'Включены',
    denied: 'Запрещены в настройках браузера',
    default: 'Нажмите, чтобы включить',
    unsupported: 'Не поддерживаются этим браузером',
  };

  return (
    <div>
      <PageHeader title="Ещё" />
      <div className="mx-4 mb-4 rounded-xl bg-surface p-4">
        <div className="flex items-center gap-3">
          <span className="flex h-12 w-12 shrink-0 items-center justify-center rounded-full bg-accent text-lg font-bold uppercase text-on-accent">{Array.from(name)[0]}</span>
          <div className="min-w-0 flex-1">
            <div className="truncate font-semibold">{name}</div>
            <div className="truncate text-xs text-muted">
              {me.is_admin ? 'Администратор' : 'Пользователь'}
              {me.email ? ` · ${me.email}` : ''}
              {me.google_email ? ` · Google: ${me.google_email}` : ''}
            </div>
          </div>
          {draft === null && <IconButton icon="edit" label="Изменить отображаемый ник" onClick={() => setDraft(me.display_name ?? '')} />}
        </div>
        {STANDALONE && !me.google_email && auth.data?.google_web_enabled && auth.data.google_client_id && (
          <div className="mt-4">
            {linkGoogle ? <><p className="mb-2 text-sm text-muted">Привязать Google к аккаунту {me.username}</p>
              <GoogleLogin clientId={auth.data.google_client_id} link onLogin={updateMe} /></> :
              <Button type="button" block onClick={() => setLinkGoogle(true)}>Привязать Google</Button>}
          </div>
        )}
        {draft !== null && <form onSubmit={saveName} className="mt-4 space-y-3">
          <Field label="Отображаемый ник">
            <input autoFocus className="input" type="text" value={draft} maxLength={40}
              onChange={(event) => setDraft(event.target.value)} placeholder={profileName({ ...me, display_name: null })} />
          </Field>
          <p className="text-xs text-muted">Логин не меняется. Чтобы вернуть имя по умолчанию, очистите поле.</p>
          <div className="flex flex-wrap justify-end gap-2">
            <Button type="button" disabled={saving} onClick={() => setDraft(null)}>Отмена</Button>
            <Button type="submit" variant="primary" busy={saving}>Сохранить</Button>
          </div>
        </form>}
      </div>

      <ul className="mx-4 overflow-hidden rounded-xl bg-surface">
        {STANDALONE && <Item icon="sparkle" to="/assistant" title="Ассистент" sub="Скриншот, список или просьба — найдёт и скачает" />}
        {STANDALONE && (
          <Item
            icon="shuffleSmart"
            title="Умное перемешивание в режимах"
            sub="Кнопка перемешивания в плейлисте и «Понравившихся» добавляет рекомендации"
            onClick={() => setSmartEnabled(!smart)}
            right={<Switch on={smart} />}
          />
        )}
        <Item icon="upload" to="/upload" title="Загрузить файлы" sub="Свои аудиофайлы с телефона" />
        <Item icon="playlist" to="/playlists" title="Плейлисты" sub="Ваши плейлисты в Navidrome" />
        <Item icon="transfer" to="/import" title="Перенести музыку" sub="Из Яндекс Музыки и Spotify: ♥, плейлисты, альбомы" />
        {me.is_admin && <Item icon="user" to="/admin" title="Пользователи" sub="Аккаунты, музыка и расходы на ИИ" />}
        {me.is_admin && <SoulseekSettings />}
        {/* the player is here: in the browser, and the app's own on Android */}
        <Item icon="install" href="/app/latest.apk" title="Приложение для Android" sub="HomeMusic: офлайн, плеер в шторке, тот же аккаунт" />
        {me.public_music_url && <Item icon="external" href={me.public_music_url} title="Navidrome" sub="Веб-интерфейс библиотеки" />}
        <Item
          icon="bell"
          title="Уведомления"
          sub={permText[perm]}
          onClick={perm === 'default' ? enableNotifications : undefined}
          right={perm === 'granted' ? <Icon name="check" size={20} className="text-accent" /> : undefined}
        />
        {canInstall && !standalone && <Item icon="install" title="Установить приложение" sub="На домашний экран, с «Поделиться» → HomeMusic" onClick={install} />}
        <Item icon="logout" title="Выйти" onClick={doLogout} danger />
      </ul>

      <p className="px-6 py-6 text-center text-xs text-dim">HomeMusic · личный музыкальный сервис</p>
    </div>
  );
}

const SOULSEEK_STATE: Record<SoulseekStatusOut['state'], string> = {
  disabled: 'Источник выключен',
  unreachable: 'slskd недоступен',
  auth_error: 'Ошибка ключа API',
  connecting: 'Вход в сеть Soulseek',
  disconnected: 'Нет подключения к сети Soulseek',
  ready: 'Подключён к сети Soulseek',
};

function SoulseekSettings() {
  const res = useAsync((signal) => api.soulseekStatus(false, signal), []);
  const [busy, setBusy] = useState(false);
  const run = async () => {
    if (busy) return;
    setBusy(true);
    const result = await attempt(() => api.soulseekStatus(true));
    if (result) res.setData(result);
    setBusy(false);
  };
  const status = res.data;
  // Soulseek is off unless its account is configured: nothing to check then
  if (!status || status.state === 'disabled') return null;
  const summary = status?.search_error ? 'Пробный поиск не ответил'
    : status?.search_matches != null ? `Поиск ответил: ${status.search_matches} файлов`
    : status ? SOULSEEK_STATE[status.state] : 'Проверить подключение и поиск';
  return (
    <Item icon="search" title="Проверить Soulseek" onClick={run}
      sub={busy ? 'Проверяем…' : summary}
      right={busy ? <Spinner size={18} /> : undefined} />
  );
}

function Switch({ on }: { on: boolean }) {
  return (
    <span role="switch" aria-checked={on} className={cx('relative h-6 w-10 shrink-0 rounded-full transition-colors', on ? 'bg-accent' : 'bg-line')}>
      <span className={cx('absolute top-0.5 h-5 w-5 rounded-full bg-white shadow transition-all', on ? 'left-[18px]' : 'left-0.5')} />
    </span>
  );
}

function Item({
  icon,
  title,
  sub,
  to,
  href,
  onClick,
  right,
  danger,
}: {
  icon: IconName;
  title: string;
  sub?: string;
  to?: string;
  href?: string;
  onClick?: () => void;
  right?: ReactNode;
  danger?: boolean;
}) {
  const inner = (
    <>
      <Icon name={icon} size={22} className={danger ? 'text-danger' : 'text-muted'} />
      <span className="min-w-0 flex-1">
        <span className={cx('block', danger && 'text-danger')}>{title}</span>
        {sub && <span className="block truncate text-xs text-muted">{sub}</span>}
      </span>
      {right ?? ((to || href || onClick) && <Icon name={href ? 'external' : 'chevron'} size={18} className="text-dim" />)}
    </>
  );
  const cls = 'flex min-h-16 w-full items-center gap-4 px-4 py-2 text-left hover:bg-fg/5';
  return (
    <li className="border-b border-line/60 last:border-0">
      {to ? (
        <Link to={to} className={cls}>
          {inner}
        </Link>
      ) : href ? (
        <a href={href} target="_blank" rel="noopener noreferrer" className={cls}>
          {inner}
        </a>
      ) : onClick ? (
        <button type="button" onClick={onClick} className={cls}>
          {inner}
        </button>
      ) : (
        <div className={cls}>{inner}</div>
      )}
    </li>
  );
}
