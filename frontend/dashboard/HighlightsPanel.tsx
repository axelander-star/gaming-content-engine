"use client";

// Instagram highlights per channel: the engine proposes names, draws covers and
// stories in the channel's colours and publishes the stories after approval.
// Creating the highlight itself is only possible in the Instagram app (no API).

import { useCallback, useEffect, useRef, useState } from "react";

import { Badge, ErrorText, Section } from "@/components/ui";
import { api } from "@/lib/api";
import type {
  HighlightPackage,
  HighlightStatus,
  InstagramHighlight,
} from "@/lib/types";

const STATUS: Record<
  HighlightStatus,
  { label: string; tone: "ok" | "neutral" | "info" | "danger" }
> = {
  draft: { label: "Entwurf", tone: "neutral" },
  queued: { label: "Wird veröffentlicht", tone: "info" },
  posted: { label: "Stories online", tone: "ok" },
  simulated: { label: "Test (nicht gepostet)", tone: "info" },
  failed: { label: "Fehler", tone: "danger" },
};

type PackageState = "open" | "error" | "busy" | "online" | "test";

const PACKAGE_STATE: Record<
  PackageState,
  { label: string; tone: "ok" | "neutral" | "info" | "danger" }
> = {
  error: { label: "Fehler", tone: "danger" },
  busy: { label: "Wird veröffentlicht", tone: "info" },
  open: { label: "Noch nicht veröffentlicht", tone: "neutral" },
  test: { label: "Nur getestet", tone: "info" },
  online: { label: "Alle online", tone: "ok" },
};

/** One word for the whole channel; what needs the operator comes first. */
export function packageState(pkg: HighlightPackage): PackageState {
  const st = pkg.highlights.map((h) => h.status);
  if (st.includes("failed")) return "error";
  if (st.includes("queued")) return "busy";
  if (st.includes("draft")) return "open";
  if (st.includes("simulated")) return "test";
  return "online";
}

const ORDER: PackageState[] = ["error", "busy", "open", "test", "online"];

function matches(pkg: HighlightPackage, query: string): boolean {
  const q = query.trim().toLowerCase();
  if (!q) return true;
  const text = [
    pkg.channel_name,
    ...pkg.highlights.flatMap((h) => [h.title, h.blurb]),
  ];
  return text.some((t) => t.toLowerCase().includes(q));
}

function HighlightCard({
  item,
  titleMax,
  canEdit,
  onSave,
}: {
  item: InstagramHighlight;
  titleMax: number;
  canEdit: boolean;
  onSave: (id: number, title: string, symbol: string) => Promise<boolean>;
}) {
  const [editing, setEditing] = useState(false);
  const [title, setTitle] = useState(item.title);
  const [symbol, setSymbol] = useState(item.symbol);
  const st = STATUS[item.status];

  return (
    <li className="hl-item" aria-label={`Highlight ${item.title}`}>
      <a
        href={api.highlightCoverUrl(item.id, item.version)}
        download
        title="Cover herunterladen"
        className="hl-cover"
      >
        {/* eslint-disable-next-line @next/next/no-img-element */}
        <img
          src={api.highlightCoverUrl(item.id, item.version)}
          alt={`Cover ${item.title}`}
        />
      </a>
      {editing ? (
        <form
          className="hl-edit"
          onSubmit={(e) => {
            e.preventDefault();
            void onSave(item.id, title, symbol).then(
              (ok) => ok && setEditing(false),
            );
          }}
        >
          <input
            aria-label="Name"
            value={title}
            maxLength={titleMax}
            onChange={(e) => setTitle(e.target.value)}
          />
          <input
            aria-label="Symbol"
            value={symbol}
            maxLength={4}
            onChange={(e) => setSymbol(e.target.value)}
            className="hl-symbol"
          />
          <button type="submit" className="btn btn-small btn-primary">
            Speichern
          </button>
        </form>
      ) : (
        <strong className="hl-title">{item.title}</strong>
      )}
      <Badge tone={st.tone}>{st.label}</Badge>
      <p className="small muted hl-blurb">{item.blurb}</p>
      <div className="hl-stories">
        {item.stories.map((s) => (
          <a
            key={s.index}
            href={api.highlightStoryUrl(item.id, s.index, item.version)}
            download
            className="small"
            title="Story herunterladen"
          >
            Story {s.index + 1}
            {s.posted ? " ✓" : ""}
          </a>
        ))}
      </div>
      {item.error && <p className="small error">{item.error}</p>}
      {canEdit && !editing && item.status !== "queued" && (
        <button
          type="button"
          className="btn btn-ghost small"
          onClick={() => setEditing(true)}
        >
          Ändern
        </button>
      )}
    </li>
  );
}

function PackageCard({
  pkg,
  canEdit,
  open: expanded,
  onToggle,
  onChange,
}: {
  pkg: HighlightPackage;
  canEdit: boolean;
  open: boolean;
  onToggle: () => void;
  onChange: (pkg: HighlightPackage) => void;
}) {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const open = pkg.highlights.filter(
    (h) => h.status === "draft" || h.status === "failed",
  );
  const queued = pkg.highlights.some((h) => h.status === "queued");

  async function act(fn: () => Promise<HighlightPackage>, done?: string) {
    setBusy(true);
    setError(null);
    try {
      onChange(await fn());
      if (done) setNotice(done);
      return true;
    } catch (e) {
      setError((e as Error).message);
      return false;
    } finally {
      setBusy(false);
    }
  }

  const state = PACKAGE_STATE[packageState(pkg)];
  const online = pkg.highlights.filter((h) => h.status === "posted").length;

  return (
    <article
      className="card hl-package"
      aria-label={`Highlights ${pkg.channel_name}`}
    >
      <button
        type="button"
        className="hl-row"
        aria-expanded={expanded}
        onClick={onToggle}
        title={expanded ? "Zuklappen" : "Aufklappen"}
      >
        <span className="hl-row-name">
          <strong>{pkg.channel_name}</strong>{" "}
          <span className="muted small">({pkg.language.toUpperCase()})</span>
        </span>
        <span className="hl-row-covers" aria-hidden="true">
          {pkg.highlights.map((h) => (
            // eslint-disable-next-line @next/next/no-img-element
            <img
              key={h.id}
              src={api.highlightCoverUrl(h.id, h.version)}
              alt=""
            />
          ))}
        </span>
        <span className="small muted">
          {online}/{pkg.highlights.length} online
        </span>
        <Badge tone={state.tone}>{state.label}</Badge>
        <span className="hl-row-caret" aria-hidden="true">
          {expanded ? "▴" : "▾"}
        </span>
      </button>
      {expanded && (
        <>
          <div className="cs-task-head hl-actions">
            <div className="row-actions">
              <a
                className="btn btn-ghost btn-small"
                href={api.highlightZipUrl(pkg.channel_id)}
                download
              >
                Alles herunterladen (ZIP)
              </a>
              {canEdit && (
                <button
                  type="button"
                  className="btn btn-ghost btn-small"
                  disabled={busy || queued}
                  onClick={() =>
                    void act(
                      () => api.regenerateHighlights(pkg.channel_id),
                      "Neu vorgeschlagen.",
                    )
                  }
                >
                  Neu vorschlagen
                </button>
              )}
              {canEdit && open.length > 0 && (
                <button
                  type="button"
                  className="btn btn-primary btn-small"
                  disabled={busy || queued}
                  onClick={() =>
                    void act(
                      async () =>
                        (await api.publishHighlights(pkg.channel_id)).package,
                      pkg.live
                        ? "Freigegeben. Die Stories gehen jetzt nacheinander online."
                        : "Testmodus: Die Veröffentlichung wird nur simuliert, es wird nichts gepostet.",
                    )
                  }
                >
                  {pkg.live
                    ? "Stories veröffentlichen"
                    : "Veröffentlichen testen"}
                </button>
              )}
            </div>
          </div>
          {!pkg.live && (
            <p className="small muted">
              Testmodus: Die Engine postet keine Stories. Lade sie herunter und
              poste sie selbst, oder schalte den Live-Modus ein.
            </p>
          )}
          {pkg.live && !pkg.connected && (
            <p className="small">
              <Badge tone="danger">Nicht verbunden</Badge> Instagram zuerst
              unter Einstellungen → Kanäle verbinden.
            </p>
          )}
          <ul className="hl-list">
            {pkg.highlights.map((h) => (
              <HighlightCard
                key={`${h.id}-${h.version}`}
                item={h}
                titleMax={pkg.title_max}
                canEdit={canEdit}
                onSave={(id, title, symbol) =>
                  act(() => api.editHighlight(id, { title, symbol }))
                }
              />
            ))}
          </ul>
          <details className="hl-guide">
            <summary>So kommen sie in dein Profil (ca. 3 Minuten)</summary>
            <ol>
              {pkg.guide.map((step) => (
                <li key={step}>{step}</li>
              ))}
            </ol>
            <p className="small muted">
              Instagram lässt Highlights nur in der App anlegen, nicht über die
              offizielle Schnittstelle. Alles andere macht die Engine.
            </p>
          </details>
        </>
      )}
      {notice && (
        <p className="small" role="status">
          {notice}
        </p>
      )}
      <ErrorText error={error} />
    </article>
  );
}

type Filter = "all" | "todo" | "online" | "error";

const FILTERS: { value: Filter; label: string }[] = [
  { value: "all", label: "Alle" },
  { value: "todo", label: "Noch zu tun" },
  { value: "online", label: "Online" },
  { value: "error", label: "Fehler" },
];

function inFilter(pkg: HighlightPackage, filter: Filter): boolean {
  const st = packageState(pkg);
  if (filter === "online") return st === "online";
  if (filter === "error") return st === "error";
  if (filter === "todo") return st !== "online";
  return true;
}

/** Few channels: what needs work starts open. Many channels: everything starts closed. */
const AUTO_OPEN_MAX = 3;

export function HighlightsPanel({ canEdit }: { canEdit: boolean }) {
  const [packages, setPackages] = useState<HighlightPackage[] | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [query, setQuery] = useState("");
  const [filter, setFilter] = useState<Filter>("all");
  const [toggled, setToggled] = useState<Record<number, boolean>>({});

  const firstLoad = useRef(true);
  const load = useCallback(async () => {
    const all = await api.instagramHighlights();
    setPackages(all);
    if (firstLoad.current) {
      firstLoad.current = false;
      // many accounts: start with what still needs work, finished ones stay out of the way
      if (all.length > AUTO_OPEN_MAX && all.some((p) => inFilter(p, "todo"))) setFilter("todo");
    }
  }, []);

  useEffect(() => {
    load().catch((e: Error) => setError(e.message));
  }, [load]);

  // while stories are going out, look again every few seconds
  const busy =
    packages?.some((p) => p.highlights.some((h) => h.status === "queued")) ??
    false;
  useEffect(() => {
    if (!busy) return;
    const t = window.setInterval(
      () => void load().catch(() => undefined),
      5000,
    );
    return () => window.clearInterval(t);
  }, [busy, load]);

  if (packages !== null && packages.length === 0 && !error) return null;

  const shown = (packages ?? [])
    .filter((p) => inFilter(p, filter) && matches(p, query))
    .sort(
      (a, b) =>
        ORDER.indexOf(packageState(a)) - ORDER.indexOf(packageState(b)) ||
        a.channel_name.localeCompare(b.channel_name),
    );
  const isOpen = (p: HighlightPackage): boolean => {
    const own = toggled[p.channel_id];
    if (own !== undefined) return own;
    if (shown.length === 1) return true; // a search that finds one channel opens it
    return (
      (packages?.length ?? 0) <= AUTO_OPEN_MAX && packageState(p) !== "online"
    );
  };
  const count = (f: Filter) =>
    (packages ?? []).filter((p) => inFilter(p, f)).length;

  return (
    <Section title="Instagram-Highlights">
      <p className="muted small">
        Für jeden Instagram-Kanal schlägt die Engine passende Highlights vor und
        gestaltet Cover und Stories in den Farben des Kanals.
      </p>
      <ErrorText error={error} />
      {packages !== null && packages.length > 1 && (
        <div className="filters hl-filters">
          <label>
            Suche
            <input
              type="search"
              value={query}
              onChange={(e) => setQuery(e.target.value)}
              placeholder="Kanal oder Highlight, z. B. Rekorde"
              aria-label="Highlights durchsuchen"
            />
          </label>
          <div className="chip-row" role="group" aria-label="Filter">
            {FILTERS.map((f) => (
              <button
                key={f.value}
                type="button"
                className={`chip chip-btn${filter === f.value ? " chip-active" : ""}`}
                aria-pressed={filter === f.value}
                onClick={() => setFilter(f.value)}
              >
                {f.label} ({count(f.value)})
              </button>
            ))}
          </div>
        </div>
      )}
      {packages === null ? (
        <p className="muted">Lädt …</p>
      ) : shown.length === 0 ? (
        <p className="muted">Nichts gefunden.</p>
      ) : (
        <div className="hl-packages">
          {shown.map((p) => (
            <PackageCard
              key={p.channel_id}
              pkg={p}
              canEdit={canEdit}
              open={isOpen(p)}
              onToggle={() =>
                setToggled((t) => ({ ...t, [p.channel_id]: !isOpen(p) }))
              }
              onChange={(next) =>
                setPackages((all) =>
                  (all ?? []).map((x) =>
                    x.channel_id === next.channel_id ? next : x,
                  ),
                )
              }
            />
          ))}
        </div>
      )}
    </Section>
  );
}
