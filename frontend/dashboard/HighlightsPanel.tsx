"use client";

// Instagram highlights per channel: the engine proposes names, draws covers and
// stories in the channel's colours and publishes the stories after approval.
// Creating the highlight itself is only possible in the Instagram app (no API).

import { useCallback, useEffect, useState } from "react";

import { Badge, ErrorText, Section } from "@/components/ui";
import { api } from "@/lib/api";
import type { HighlightPackage, HighlightStatus, InstagramHighlight } from "@/lib/types";

const STATUS: Record<HighlightStatus, { label: string; tone: "ok" | "neutral" | "info" | "danger" }> = {
  draft: { label: "Entwurf", tone: "neutral" },
  queued: { label: "Wird veröffentlicht", tone: "info" },
  posted: { label: "Stories online", tone: "ok" },
  simulated: { label: "Test (nicht gepostet)", tone: "info" },
  failed: { label: "Fehler", tone: "danger" },
};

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
        <img src={api.highlightCoverUrl(item.id, item.version)} alt={`Cover ${item.title}`} />
      </a>
      {editing ? (
        <form
          className="hl-edit"
          onSubmit={(e) => {
            e.preventDefault();
            void onSave(item.id, title, symbol).then((ok) => ok && setEditing(false));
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
        <button type="button" className="btn btn-ghost small" onClick={() => setEditing(true)}>
          Ändern
        </button>
      )}
    </li>
  );
}

function PackageCard({
  pkg,
  canEdit,
  onChange,
}: {
  pkg: HighlightPackage;
  canEdit: boolean;
  onChange: (pkg: HighlightPackage) => void;
}) {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const open = pkg.highlights.filter((h) => h.status === "draft" || h.status === "failed");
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

  return (
    <article className="card" aria-label={`Highlights ${pkg.channel_name}`}>
      <div className="cs-task-head">
        <h3>
          {pkg.channel_name} <span className="muted small">({pkg.language.toUpperCase()})</span>
        </h3>
        <div className="row-actions">
          <a className="btn btn-ghost btn-small" href={api.highlightZipUrl(pkg.channel_id)} download>
            Alles herunterladen (ZIP)
          </a>
          {canEdit && (
            <button
              type="button"
              className="btn btn-ghost btn-small"
              disabled={busy || queued}
              onClick={() => void act(() => api.regenerateHighlights(pkg.channel_id), "Neu vorgeschlagen.")}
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
                  async () => (await api.publishHighlights(pkg.channel_id)).package,
                  pkg.live
                    ? "Freigegeben. Die Stories gehen jetzt nacheinander online."
                    : "Testmodus: Die Veröffentlichung wird nur simuliert, es wird nichts gepostet.",
                )
              }
            >
              {pkg.live ? "Stories veröffentlichen" : "Veröffentlichen testen"}
            </button>
          )}
        </div>
      </div>
      {!pkg.live && (
        <p className="small muted">
          Testmodus: Die Engine postet keine Stories. Lade sie herunter und poste sie selbst, oder
          schalte den Live-Modus ein.
        </p>
      )}
      {pkg.live && !pkg.connected && (
        <p className="small">
          <Badge tone="danger">Nicht verbunden</Badge> Instagram zuerst unter Einstellungen →
          Kanäle verbinden.
        </p>
      )}
      <ul className="hl-list">
        {pkg.highlights.map((h) => (
          <HighlightCard
            key={`${h.id}-${h.version}`}
            item={h}
            titleMax={pkg.title_max}
            canEdit={canEdit}
            onSave={(id, title, symbol) => act(() => api.editHighlight(id, { title, symbol }))}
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
          Instagram lässt Highlights nur in der App anlegen, nicht über die offizielle
          Schnittstelle. Alles andere macht die Engine.
        </p>
      </details>
      {notice && (
        <p className="small" role="status">
          {notice}
        </p>
      )}
      <ErrorText error={error} />
    </article>
  );
}

export function HighlightsPanel({ canEdit }: { canEdit: boolean }) {
  const [packages, setPackages] = useState<HighlightPackage[] | null>(null);
  const [error, setError] = useState<string | null>(null);

  const load = useCallback(async () => {
    setPackages(await api.instagramHighlights());
  }, []);

  useEffect(() => {
    load().catch((e: Error) => setError(e.message));
  }, [load]);

  // while stories are going out, look again every few seconds
  const busy = packages?.some((p) => p.highlights.some((h) => h.status === "queued")) ?? false;
  useEffect(() => {
    if (!busy) return;
    const t = window.setInterval(() => void load().catch(() => undefined), 5000);
    return () => window.clearInterval(t);
  }, [busy, load]);

  if (packages !== null && packages.length === 0 && !error) return null;

  return (
    <Section title="Instagram-Highlights">
      <p className="muted small">
        Für jeden Instagram-Kanal schlägt die Engine passende Highlights vor und gestaltet Cover
        und Stories in den Farben des Kanals.
      </p>
      <ErrorText error={error} />
      {packages === null ? (
        <p className="muted">Lädt …</p>
      ) : (
        <div className="cs-tasks">
          {packages.map((p) => (
            <PackageCard
              key={p.channel_id}
              pkg={p}
              canEdit={canEdit}
              onChange={(next) =>
                setPackages((all) =>
                  (all ?? []).map((x) => (x.channel_id === next.channel_id ? next : x)),
                )
              }
            />
          ))}
        </div>
      )}
    </Section>
  );
}
