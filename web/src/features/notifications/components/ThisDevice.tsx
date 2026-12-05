import { useMutation, useQueryClient } from "@tanstack/react-query";
import { useEffect, useState, useSyncExternalStore, type ReactNode } from "react";
import { errorMessage } from "~/features/common/api/utils";
import { hhmm, shortDay } from "~/features/common/formatting/utils/date";
import { Button } from "~/features/common/ui/components/Button";
import { HelpText } from "~/features/common/ui/components/Field";
import { Icon } from "~/features/common/ui/components/Icon";
import { Notice } from "~/features/common/ui/components/Notice";
import { Pill } from "~/features/common/ui/components/Pill";
import { useToast } from "~/features/common/ui/components/Toast";
import { addDevice, removeDevice, sendTest } from "~/features/notifications/api";
import type { PushDevice } from "~/features/notifications/types";
import { InstallPrompt } from "~/features/notifications/components/InstallPrompt";
import {
  arrival,
  browserName,
  currentSubscription,
  deviceId,
  pushSupport,
  subscribe,
  subscribeSupport,
  type PushSupport,
} from "~/features/notifications/utils/push";
import { SettingsSection } from "~/features/settings/components/SettingsSection";

/** "14:05" today, else "Fri 2 Oct". */
function when(ts: number): string {
  const d = new Date(ts * 1000);
  return d.toDateString() === new Date().toDateString() ? hhmm(ts) : shortDay.format(d);
}

const MISSING =
  "The last one didn't reach it. On a computer the browser has to be running (in the background is fine); on a phone, check battery saving isn't stopping the browser.";

/** A test to this device, followed until it arrives: the page asks again a few times, as the device reports back. */
function useTestFollow(devices: PushDevice[], mine: string | null | undefined) {
  const qc = useQueryClient();
  const [sentAt, setSentAt] = useState<number | null>(null);
  const [late, setLate] = useState(false);
  useEffect(() => {
    if (sentAt == null) return;
    const timers = [3000, 8000, 15000].map((ms) =>
      window.setTimeout(() => qc.invalidateQueries({ queryKey: ["notifications"] }), ms),
    );
    timers.push(window.setTimeout(() => setLate(true), 16000));
    return () => timers.forEach((t) => window.clearTimeout(t));
  }, [sentAt, qc]);
  const device = devices.find((d) => d.id === mine);
  const arrived = sentAt != null && device?.last_seen != null && device.last_seen >= sentAt - 5;
  const sent = (ts: number) => {
    setLate(false);
    setSentAt(ts);
  };
  return { sent, arrived, late: sentAt != null && late && !arrived };
}

const failed = (e: unknown, fallback: string) =>
  e instanceof Error && !("status" in e) ? e.message : errorMessage(e, fallback);

/** Why this browser can't have notifications, and what to do about it. */
function Blocked({ support }: { support: Exclude<PushSupport, "ready"> }): ReactNode {
  if (support === "insecure")
    return (
      <Notice tone="plain" className="flex flex-col gap-2 leading-5">
        <span>
          <strong className="font-semibold text-ink">Notifications need a secure (https://) address.</strong> Browsers
          only allow them on a secure page, and this dashboard is open over plain http://.
        </span>
        <span>
          The easiest way to get one is <strong className="font-semibold text-ink">Tailscale</strong>: install it on the
          server and on your phone, run <code className="font-mono text-xs">tailscale serve --bg 8080</code> on the
          server, and open the https://….ts.net address it shows. Nothing is opened up to the internet. A reverse proxy
          with a certificate (such as Caddy or a Cloudflare tunnel) works too, and on the server itself,
          http://localhost does.
        </span>
        <span>Until then, ntfy (below) sends notifications to your phone without any of this.</span>
      </Notice>
    );
  if (support === "ios-install")
    return (
      <Notice tone="plain" className="leading-5">
        On an iPhone or iPad, notifications only work once the dashboard is on your home screen: tap{" "}
        <strong className="font-semibold text-ink">Share</strong>, then{" "}
        <strong className="font-semibold text-ink">Add to Home Screen</strong>, open WattsMyPower from there, and come
        back to Settings → Notifications.
      </Notice>
    );
  if (support === "denied")
    return (
      <Notice tone="plain" className="leading-5">
        Notifications are blocked for this site. Allow them in your browser&apos;s settings for this address, then
        reload the page.
      </Notice>
    );
  return (
    <Notice tone="plain" className="leading-5">
      This browser can&apos;t show notifications from websites. Chrome, Edge, Firefox and Safari can, or use ntfy below.
    </Notice>
  );
}

/** Notifications on this device, and every browser that gets them. */
export function ThisDevice({ publicKey, devices }: { publicKey: string; devices: PushDevice[] }) {
  const qc = useQueryClient();
  const toast = useToast();
  // Worked out in the browser (the page shell is rendered ahead of time, without one), and again once permission has
  // been asked for.
  const support = useSyncExternalStore<PushSupport | null>(subscribeSupport, pushSupport, () => null);
  // This browser's subscription id, if it has one; undefined while that's being found out.
  const [found, setFound] = useState<string | null | undefined>(undefined);
  const mine = support === "ready" ? found : null;
  const changed = () => qc.invalidateQueries({ queryKey: ["notifications"] });

  useEffect(() => {
    if (support !== "ready") return;
    currentSubscription()
      .then((sub) => (sub ? deviceId(sub.endpoint) : null))
      .then(setFound, () => setFound(null));
  }, [support]);

  const on = mine != null && devices.some((d) => d.id === mine);
  const turnOn = useMutation({
    mutationFn: async () => {
      const sub = await subscribe(publicKey);
      return addDevice(sub.toJSON(), browserName());
    },
    onSuccess: (device) => {
      setFound(device.id);
      toast("Notifications are on for this device.");
      changed();
    },
  });
  const turnOff = useMutation({
    mutationFn: async () => {
      if (mine) await removeDevice(mine);
      await (await currentSubscription())?.unsubscribe();
    },
    onSuccess: () => {
      setFound(null);
      toast("Notifications are off for this device.");
      changed();
    },
  });
  const follow = useTestFollow(devices, mine);
  const test = useMutation({
    mutationFn: (id: string) => sendTest(id),
    onMutate: () => follow.sent(Math.floor(Date.now() / 1000)),
  });

  const detail =
    support === null || mine === undefined
      ? "Checking this device…"
      : on
        ? "Notifications arrive here, even with the dashboard closed."
        : support === "ready"
          ? "Get notifications as this device's own, even with the dashboard closed. No account needed."
          : support === "ios-install"
            ? "Add the dashboard to your home screen first, as above."
            : "Not available here yet.";

  return (
    <SettingsSection
      id="h-device"
      title="This device"
      sub="Notifications as your phone's or computer's own, from the browser or app you use the dashboard in."
    >
      <InstallPrompt />
      <div className="flex flex-wrap items-center gap-4">
        <div className="flex size-11 flex-none items-center justify-center rounded-full bg-canvas text-ink">
          <Icon name="bell" size={22} />
        </div>
        <div className="flex min-w-[200px] flex-1 flex-col gap-0.5">
          <div className="flex flex-wrap items-center gap-2 text-[15px] font-semibold">
            Notifications
            {support === "ready" && mine !== undefined && (
              <Pill tone={on ? "ok" : "neutral"} size="sm">
                {on ? "On" : "Off"}
              </Pill>
            )}
          </div>
          <span className="text-[13px] text-ink-muted">{detail}</span>
        </div>
        {support === "ready" && mine !== undefined && (
          <div className="flex flex-wrap items-center gap-3">
            {on ? (
              <>
                <Button variant="outline" size="sm" disabled={test.isPending} onClick={() => test.mutate(mine)}>
                  {test.isPending ? "Sending…" : "Send a test"}
                </Button>
                <Button variant="muted-link" size="sm" disabled={turnOff.isPending} onClick={() => turnOff.mutate()}>
                  {turnOff.isPending ? "Turning off…" : "Turn off"}
                </Button>
              </>
            ) : (
              <Button size="sm" disabled={turnOn.isPending} onClick={() => turnOn.mutate()}>
                {turnOn.isPending ? "Turning on…" : "Turn on notifications"}
              </Button>
            )}
          </div>
        )}
      </div>
      {/* On an iPhone the install prompt above already says how, so the steps aren't given twice. */}
      {support && support !== "ready" && support !== "ios-install" && <Blocked support={support} />}
      <div aria-live="polite" className="flex flex-col gap-1 empty:hidden">
        {test.isSuccess && test.variables === mine && (
          <HelpText tone={follow.late ? "bad" : undefined}>
            {follow.arrived
              ? "It reached this device. If nothing popped up, notifications for this browser are turned off in your phone's or computer's settings, or Focus or Do Not Disturb is on."
              : follow.late
                ? "It hasn't reached this device. The push service took it, so reload the page and try again; if it still doesn't come, turn notifications off and on again here."
                : "Test sent. It should pop up in a few seconds."}
          </HelpText>
        )}
        {test.isError && test.variables === mine && <HelpText tone="bad">{errorMessage(test.error)}</HelpText>}
        {turnOn.isError && (
          <HelpText tone="bad">{failed(turnOn.error, "Notifications couldn't be turned on. Try again.")}</HelpText>
        )}
        {turnOff.isError && <HelpText tone="bad">{errorMessage(turnOff.error)}</HelpText>}
      </div>
      {devices.length > 0 && (
        <div className="flex flex-col">
          <h3 className="pb-1 text-xs font-semibold tracking-wide text-ink-label uppercase">Getting notifications</h3>
          <ul className="m-0 list-none p-0">
            {devices.map((d) => (
              <DeviceRow key={d.id} device={d} mine={d.id === mine} />
            ))}
          </ul>
        </div>
      )}
    </SettingsSection>
  );
}

/** A browser getting notifications: when it was added, how the last one went, a test, and removing it. */
function DeviceRow({ device: d, mine }: { device: PushDevice; mine: boolean }) {
  const qc = useQueryClient();
  const toast = useToast();
  const test = useMutation({ mutationFn: () => sendTest(d.id) });
  const remove = useMutation({
    mutationFn: () => removeDevice(d.id),
    onSuccess: () => {
      toast(`${d.name} won't get notifications any more.`);
      qc.invalidateQueries({ queryKey: ["notifications"] });
    },
  });
  return (
    <li className="flex flex-wrap items-center gap-x-4 gap-y-2 border-t border-line-subtle py-3 first:border-t-0">
      <div className="flex min-w-[200px] flex-1 flex-col gap-0.5">
        <span className="flex flex-wrap items-center gap-2 text-sm font-semibold">
          {d.name}
          {mine && (
            <Pill tone="brand" size="sm">
              This device
            </Pill>
          )}
        </span>
        <span className="text-xs text-ink-muted">
          Added {when(d.created_at)}
          {d.last_sent ? ` · last notified ${when(d.last_sent)}` : " · nothing sent yet"}
          {arrival(d) === "arrived" && " · it arrived"}
        </span>
        {d.last_error && <span className="text-xs text-bad">{d.last_error}</span>}
        {arrival(d) === "missing" && <span className="text-xs text-bad">{MISSING}</span>}
        {test.isSuccess && <HelpText>Test sent.</HelpText>}
        {(test.error ?? remove.error) && <HelpText tone="bad">{errorMessage(test.error ?? remove.error)}</HelpText>}
      </div>
      {!mine && (
        <div className="flex items-center gap-3">
          <Button variant="outline" size="sm" disabled={test.isPending} onClick={() => test.mutate()}>
            {test.isPending ? "Sending…" : "Send a test"}
          </Button>
          <Button variant="muted-link" size="sm" disabled={remove.isPending} onClick={() => remove.mutate()}>
            Remove
          </Button>
        </div>
      )}
    </li>
  );
}
