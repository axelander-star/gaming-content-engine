"use client";

import { useCallback, useEffect, useState } from "react";
import type { FormEvent } from "react";

import { useAuth } from "@/components/AuthProvider";
import { Badge, ErrorText, PageHeader, Section } from "@/components/ui";
import { formatSeconds } from "@/dashboard/LibraryView";
import { SeriesView } from "@/dashboard/SeriesView";
import { api } from "@/lib/api";
import { formatDateTime } from "@/lib/labels";
import { hasRole } from "@/lib/roles";
import { resumableUpload } from "@/lib/upload";
import type {
  AutopilotInfo,
  ContentProject,
  Idea,
  Language,
  LibraryItem,
  Production,
  ProductionSegment,
  ProductionStatus,
} from "@/lib/types";

export const STATUS: Record<ProductionStatus, [string, "neutral" | "ok" | "warn" | "danger" | "info"]> =
  {
    draft: ["Entwurf", "neutral"],
    queued: ["Wartet", "info"],
    rendering: ["Wird gerendert", "warn"],
    done: ["Fertig", "ok"],
    failed: ["Fehler", "danger"],
  };

const SOURCE_LABELS: Record<string, string> = {
  mock: "Testskript",
  claude: "Claude",
  cloudflare: "Cloudflare-KI",
  manual: "von Hand",
};

function sourceLabel(source: string): string {
  return source
    .split("+")
    .map((s) =>
      s.startsWith("translated:")
        ? `übersetzt (${SOURCE_LABELS[s.slice(11)] ?? s.slice(11)})`
        : (SOURCE_LABELS[s] ?? s),
    )
    .join(", bearbeitet ");
}

function NewProduction({
  projects,
  onCreated,
  onError,
}: {
  projects: ContentProject[];
  onCreated: (p: Production) => void;
  onError: (msg: string) => void;
}) {
  const [projectId, setProjectId] = useState<number | "">("");
  const [ideas, setIdeas] = useState<Idea[]>([]);
  const [ideaId, setIdeaId] = useState<number | "">("");
  const [topic, setTopic] = useState("");
  const [language, setLanguage] = useState<Language>("de");
  const [busy, setBusy] = useState(false);

  useEffect(() => {
    if (projectId === "") {
      setIdeas([]);
      return;
    }
    // fresh ideas of the idea lab (trends of this topic area), best first
    api
      .ideas({ projectId })
      .then((all) =>
        setIdeas(
          all
            .filter((i) => i.status !== "rejected")
            .sort((a, b) => b.score - a.score)
            .slice(0, 20),
        ),
      )
      .catch(() => setIdeas([]));
  }, [projectId]);

  async function submit(e: FormEvent<HTMLFormElement>) {
    e.preventDefault();
    if (projectId === "") return;
    setBusy(true);
    try {
      const created = await api.createProduction({
        project_id: projectId,
        idea_id: ideaId === "" ? null : ideaId,
        topic: ideaId === "" ? topic : null,
        language,
      });
      setTopic("");
      setIdeaId("");
      onCreated(created);
    } catch (err) {
      onError((err as Error).message);
    } finally {
      setBusy(false);
    }
  }

  return (
    <Section title="Neue Produktion">
      <p className="muted small">
        Wähle einen Vorschlag aus dem Ideenlabor (aktuelle Trends deines Themenbereichs) oder
        gib ein eigenes Thema ein. Die KI schreibt das Skript; beim Erzeugen bekommt jeder
        Abschnitt ein realistisches KI-Bild, Sprecher und Untertitel.
      </p>
      <form className="source-form" aria-label="Neue Produktion" onSubmit={submit}>
        <label>
          Themenbereich
          <select
            value={projectId}
            onChange={(e) => {
              setProjectId(e.target.value ? Number(e.target.value) : "");
              setIdeaId("");
            }}
            required
          >
            <option value="">Bitte wählen</option>
            {projects
              .filter((p) => p.status === "active")
              .map((p) => (
                <option key={p.id} value={p.id}>
                  {p.name}
                </option>
              ))}
          </select>
        </label>
        <label>
          Vorschlag aus dem Ideenlabor
          <select
            value={ideaId}
            onChange={(e) => setIdeaId(e.target.value ? Number(e.target.value) : "")}
          >
            <option value="">Eigenes Thema</option>
            {ideas.map((i) => (
              <option key={i.id} value={i.id}>
                {i.title} ({i.score})
              </option>
            ))}
          </select>
        </label>
        {ideaId === "" && (
          <label>
            Thema
            <input
              value={topic}
              maxLength={300}
              placeholder="z. B. Warum Honig nie schlecht wird"
              onChange={(e) => setTopic(e.target.value)}
              required
            />
          </label>
        )}
        <label>
          Sprache
          <select value={language} onChange={(e) => setLanguage(e.target.value as Language)}>
            <option value="de">Deutsch</option>
            <option value="en">Englisch</option>
          </select>
        </label>
        <button type="submit" className="btn btn-primary" disabled={busy}>
          {busy ? "Skript entsteht …" : "Skript erstellen"}
        </button>
      </form>
    </Section>
  );
}

export function Editor({
  production,
  images,
  canEdit,
  onSaved,
  onCreated,
  onError,
}: {
  production: Production;
  images: LibraryItem[];
  canEdit: boolean;
  onSaved: (p: Production) => void;
  onCreated: (p: Production) => void;
  onError: (msg: string) => void;
}) {
  const [title, setTitle] = useState(production.title);
  const [segments, setSegments] = useState<ProductionSegment[]>(production.segments);
  const [busy, setBusy] = useState(false);
  const busyState = production.status === "queued" || production.status === "rendering";
  const editable = canEdit && !busyState;
  const dirty =
    title !== production.title || JSON.stringify(segments) !== JSON.stringify(production.segments);

  useEffect(() => {
    setTitle(production.title);
    setSegments(production.segments);
  }, [production]);

  function change(i: number, patch: Partial<ProductionSegment>) {
    setSegments(segments.map((s, j) => (j === i ? { ...s, ...patch } : s)));
  }

  function move(i: number, delta: number) {
    const j = i + delta;
    if (j < 0 || j >= segments.length) return;
    const next = [...segments];
    const [moved] = next.splice(i, 1);
    if (moved) next.splice(j, 0, moved);
    setSegments(next);
  }

  async function run(fn: () => Promise<Production>) {
    setBusy(true);
    try {
      onSaved(await fn());
    } catch (err) {
      onError((err as Error).message);
    } finally {
      setBusy(false);
    }
  }

  async function save() {
    await run(() => api.updateProduction(production.id, { title, segments }));
  }

  const [clipBusy, setClipBusy] = useState<number | null>(null);
  const [copied, setCopied] = useState<number | null>(null);

  async function copyPrompt(i: number) {
    const prompt = production.clip_prompts?.[i];
    if (!prompt) return;
    try {
      await navigator.clipboard.writeText(prompt);
      setCopied(i);
      setTimeout(() => setCopied(null), 2000);
    } catch {
      onError("Kopieren ging nicht. Bitte den Text markieren und kopieren.");
    }
  }

  /** Upload a Google Flow clip and attach it to segment ``i`` (saved at once). */
  async function uploadClip(i: number, file: File) {
    setClipBusy(i);
    try {
      const done = await resumableUpload(file, {
        purpose: "library",
        params: {
          project_id: production.project_id,
          rights_confirmed: true,
          ai_clip: true,
          title: `KI-Clip: ${title} – Abschnitt ${i + 1}`.slice(0, 300),
        },
      });
      const id = Number(done.result?.library_item_id);
      if (!Number.isFinite(id)) throw new Error("Upload ohne Mediathek-Nummer");
      const next = segments.map((s, j) => (j === i ? { ...s, clip_item_id: id } : s));
      setSegments(next);
      onSaved(await api.updateProduction(production.id, { title, segments: next }));
    } catch (err) {
      onError((err as Error).message);
    } finally {
      setClipBusy(null);
    }
  }

  async function removeClip(i: number) {
    const next = segments.map((s, j) => (j === i ? { ...s, clip_item_id: null } : s));
    setSegments(next);
    await run(() => api.updateProduction(production.id, { title, segments: next }));
  }

  async function render() {
    await run(async () => {
      if (dirty) await api.updateProduction(production.id, { title, segments });
      return api.renderProduction(production.id);
    });
  }

  const [label, tone] = STATUS[production.status];
  const result = production.result;
  const other: Language = production.language === "de" ? "en" : "de";

  async function translate() {
    setBusy(true);
    try {
      onCreated(await api.translateProduction(production.id, other));
    } catch (err) {
      onError((err as Error).message);
    } finally {
      setBusy(false);
    }
  }

  return (
    <Section title={production.title}>
      <div className="idea-meta">
        <span className="chip">{production.project}</span>
        <Badge tone={tone}>{label}</Badge>
        <span className="muted small">
          Skript: {sourceLabel(production.script_source)} · {production.language.toUpperCase()}
        </span>
        {canEdit && (
          <button
            type="button"
            className="btn btn-ghost btn-small"
            onClick={translate}
            disabled={busy}
            title="Neuer Entwurf mit denselben Bildern; Text und Stimme in der anderen Sprache"
          >
            {other === "en" ? "Englische Fassung erstellen" : "Deutsche Fassung erstellen"}
          </button>
        )}
      </div>
      {production.error_message && <p className="feed-error small">{production.error_message}</p>}

      {production.status === "done" && production.output_item_id !== null && (
        <div className="prod-result">
          <video
            controls
            preload="metadata"
            aria-label="Fertiges Video"
            poster={api.libraryFileUrl(production.output_item_id, "thumb")}
            src={api.libraryFileUrl(production.output_item_id, "original")}
          />
          <div>
            <p className="small">
              {formatSeconds(production.duration_s)} Video, gerendert in{" "}
              {production.render_seconds?.toFixed(1)} s
              {result.realtime_factor ? ` (${result.realtime_factor}× Echtzeit)` : ""}.
            </p>
            <p className="muted small">
              Stimme: {result.voice?.provider === "mock" ? "Test (stumm)" : result.voice?.provider}{" "}
              · {result.cues ?? 0} Untertitel
              {result.pictures
                ? ` · ${result.pictures.painted + result.pictures.reused} KI-Bilder`
                : ""}
              {production.rendered_at && ` · ${formatDateTime(production.rendered_at)}`}
            </p>
            {result.pictures?.note && <p className="notice small">{result.pictures.note}</p>}
            {(result.subtitle_issues ?? []).length > 0 && (
              <ul className="small">
                {(result.subtitle_issues ?? []).map((t) => (
                  <li key={t}>{t}</li>
                ))}
              </ul>
            )}
            <div className="row-actions">
              <a className="btn btn-ghost btn-small" href={api.productionSubtitlesUrl(production.id, "srt")}>
                SRT
              </a>
              <a className="btn btn-ghost btn-small" href={api.productionSubtitlesUrl(production.id, "vtt")}>
                WebVTT
              </a>
            </div>
            <p className="muted small">
              Liegt in der Mediathek. Freigabe und Veröffentlichung folgen im Freigabecenter.
            </p>
          </div>
        </div>
      )}

      <label className="stack-label">
        Titel
        <input
          value={title}
          maxLength={200}
          disabled={!editable}
          onChange={(e) => setTitle(e.target.value)}
        />
      </label>
      <ol className="seg-list">
        {segments.map((s, i) => (
          <li key={i} className="seg" aria-label={`Abschnitt ${i + 1}`}>
            <div className="seg-head">
              <strong>Abschnitt {i + 1}</strong>
              {editable && (
                <div className="row-actions">
                  <button
                    type="button"
                    className="btn btn-ghost btn-small"
                    aria-label={`Abschnitt ${i + 1} nach oben`}
                    onClick={() => move(i, -1)}
                    disabled={i === 0}
                  >
                    ↑
                  </button>
                  <button
                    type="button"
                    className="btn btn-ghost btn-small"
                    aria-label={`Abschnitt ${i + 1} nach unten`}
                    onClick={() => move(i, 1)}
                    disabled={i === segments.length - 1}
                  >
                    ↓
                  </button>
                  <button
                    type="button"
                    className="btn btn-ghost btn-small"
                    aria-label={`Abschnitt ${i + 1} entfernen`}
                    onClick={() => setSegments(segments.filter((_, j) => j !== i))}
                    disabled={segments.length === 1}
                  >
                    Entfernen
                  </button>
                </div>
              )}
            </div>
            <label>
              Überschrift im Bild
              <input
                value={s.headline}
                maxLength={60}
                disabled={!editable}
                onChange={(e) => change(i, { headline: e.target.value })}
              />
            </label>
            <label>
              Sprechtext (wird zu Untertiteln)
              <textarea
                value={s.text}
                maxLength={400}
                rows={2}
                disabled={!editable}
                onChange={(e) => change(i, { text: e.target.value })}
              />
            </label>
            <label>
              Bild
              <select
                value={s.image_item_id ?? ""}
                disabled={!editable}
                onChange={(e) =>
                  change(i, { image_item_id: e.target.value ? Number(e.target.value) : null })
                }
              >
                <option value="">Farbfläche</option>
                {images.map((img) => (
                  <option key={img.id} value={img.id}>
                    {img.title}
                  </option>
                ))}
              </select>
            </label>
            {production.clip_prompts?.[i] && (
              <div className="clip-box">
                <p className="small">
                  <strong>KI-Clip (optional, kostenlos):</strong> Prompt kopieren, in{" "}
                  <a href="https://labs.google/flow" target="_blank" rel="noreferrer">
                    Google Flow
                  </a>{" "}
                  ein Video erzeugen, herunterladen und hier hochladen. Der Clip ersetzt das Bild.
                </p>
                <p className="muted small clip-prompt">{production.clip_prompts[i]}</p>
                <div className="row-actions">
                  <button
                    type="button"
                    className="btn btn-ghost btn-small"
                    onClick={() => void copyPrompt(i)}
                  >
                    {copied === i ? "Kopiert ✓" : "Prompt kopieren"}
                  </button>
                  {s.clip_item_id ? (
                    <>
                      <Badge tone="ok">Clip #{s.clip_item_id} drin</Badge>
                      {editable && (
                        <button
                          type="button"
                          className="btn btn-ghost btn-small"
                          disabled={busy}
                          onClick={() => void removeClip(i)}
                        >
                          Clip entfernen
                        </button>
                      )}
                    </>
                  ) : (
                    editable && (
                      <label className="btn btn-ghost btn-small">
                        {clipBusy === i ? "Lädt hoch …" : "Clip hochladen"}
                        <input
                          type="file"
                          accept="video/mp4,video/quicktime"
                          hidden
                          disabled={clipBusy !== null}
                          aria-label={`KI-Clip für Abschnitt ${i + 1} hochladen`}
                          onChange={(e) => {
                            const file = e.target.files?.[0];
                            e.target.value = "";
                            if (file) void uploadClip(i, file);
                          }}
                        />
                      </label>
                    )
                  )}
                </div>
              </div>
            )}
          </li>
        ))}
      </ol>
      {editable && (
        <div className="row-actions">
          <button
            type="button"
            className="btn btn-ghost"
            disabled={segments.length >= 12}
            onClick={() => setSegments([...segments, { headline: "", text: "", image_item_id: null }])}
          >
            Abschnitt hinzufügen
          </button>
          <button type="button" className="btn btn-ghost" disabled={busy || !dirty} onClick={save}>
            Speichern
          </button>
          <button type="button" className="btn btn-primary" disabled={busy} onClick={render}>
            Video erzeugen
          </button>
        </div>
      )}
    </Section>
  );
}

/** Production autopilot (agent 28): one switch per topic area, status at a glance. */
function AutopilotPanel() {
  const { user } = useAuth();
  const canEdit = hasRole(user?.role, "operator");
  const [info, setInfo] = useState<AutopilotInfo | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [note, setNote] = useState<string | null>(null);

  const load = useCallback(() => {
    api
      .autopilot()
      .then(setInfo)
      .catch((e: Error) => setError(e.message));
  }, []);
  useEffect(load, [load]);

  async function toggle(projectId: number, enabled: boolean) {
    setError(null);
    try {
      setInfo(await api.switchAutopilot(projectId, enabled));
    } catch (e) {
      setError((e as Error).message);
    }
  }

  async function runNow() {
    setError(null);
    try {
      await api.runAutopilot();
      setNote("Autopilot prüft jetzt den Bestand und startet bei Bedarf neue Videos.");
      setTimeout(load, 5000);
    } catch (e) {
      setError((e as Error).message);
    }
  }

  async function loadVoices() {
    setError(null);
    try {
      await api.loadVoices();
      setNote("Die Stimmen werden geladen (ca. 1 bis 3 Minuten). Die Anzeige aktualisiert sich.");
      load();
    } catch (e) {
      setError((e as Error).message);
    }
  }

  // While the voices download, look again every 10 seconds.
  const voicesLoading = info?.voices.loading ?? false;
  useEffect(() => {
    if (!voicesLoading) return;
    const timer = setInterval(load, 10000);
    return () => clearInterval(timer);
  }, [voicesLoading, load]);

  if (!info) return <ErrorText error={error} />;
  const areas = info.areas.filter((a) => a.active);
  const voicesMissing = info.voices.missing.length > 0;
  return (
    <Section title="Autopilot">
      <p className="muted small">
        Der Autopilot hält je Themenbereich genug fertige Videos für die nächsten{" "}
        {info.buffer_days} Tage bereit: Er nimmt die besten aktuellen Ideen aus dem Ideenlabor,
        macht daraus Einzelvideos oder Serien (die KI entscheidet den Umfang) und erzeugt sie mit
        Sprecher, KI-Bildern und Untertiteln.{" "}
        {info.auto_publish
          ? "Automatisches Veröffentlichen ist an: fertige Videos gehen ohne Klick in den Plan."
          : "Fertige Videos warten im Freigabecenter auf deinen Klick."}{" "}
        Wie viele pro Tag erscheinen, entscheidet der Strategie-Agent je Kanal.
      </p>
      <ErrorText error={error} />
      {note && <p className="notice small">{note}</p>}
      {info.blockers.length > 0 && (
        <div className="notice small" role="status">
          <strong>Der Autopilot wartet noch:</strong>
          <ul>
            {info.blockers.map((b) => (
              <li key={b}>{b}</li>
            ))}
          </ul>
          {voicesMissing && canEdit && (
            <button
              type="button"
              className="btn btn-primary btn-small"
              disabled={info.voices.loading}
              onClick={() => void loadVoices()}
            >
              {info.voices.loading ? "Stimmen werden geladen …" : "Stimmen laden"}
            </button>
          )}
        </div>
      )}
      <ul className="feed autopilot-areas">
        {areas.map((a) => (
          <li key={a.project_id}>
            <label className="check-label">
              <input
                type="checkbox"
                checked={a.enabled}
                disabled={!canEdit}
                aria-label={`Autopilot für ${a.project}`}
                onChange={(e) => void toggle(a.project_id, e.target.checked)}
              />
              <strong>{a.project}</strong>
            </label>
            <span className="muted small">
              {a.channels === 0
                ? "Noch kein verbundener Kanal"
                : `${a.channels} Kanäle · ${a.per_day} pro Tag geplant · ${a.stock} Videos bereit oder in Arbeit`}
              {a.productions.rendering + a.productions.queued > 0 &&
                ` · ${a.productions.rendering + a.productions.queued} werden gerade erzeugt`}
              {a.series > 0 && ` · ${a.series} Serien`}
            </span>
          </li>
        ))}
      </ul>
      {info.last_summary && (
        <p className="muted small">
          Zuletzt {info.last_run_at ? formatDateTime(info.last_run_at) : ""}: {info.last_summary}
        </p>
      )}
      {canEdit && (
        <div className="row-actions">
          <button type="button" className="btn btn-ghost btn-small" onClick={runNow}>
            Autopilot jetzt starten
          </button>
        </div>
      )}
    </Section>
  );
}

/** Own production: series of many short parts, or single videos (extension E7). */
export function OwnProductionView() {
  const [tab, setTab] = useState<"series" | "single">("series");
  return (
    <>
      <PageHeader
        title="Eigenproduktion"
        description="Videos ohne fremdes Material: Skript, Stimme, eigene Bilder oder Farbflächen, Untertitel. Fertige Videos landen in der Mediathek; veröffentlicht wird nur, was du freigibst."
      />
      <AutopilotPanel />
      <div className="tabs prod-tabs" role="tablist" aria-label="Art der Produktion">
        <button
          type="button"
          role="tab"
          aria-selected={tab === "series"}
          className={`tab${tab === "series" ? " is-active" : ""}`}
          onClick={() => setTab("series")}
        >
          Serien
        </button>
        <button
          type="button"
          role="tab"
          aria-selected={tab === "single"}
          className={`tab${tab === "single" ? " is-active" : ""}`}
          onClick={() => setTab("single")}
        >
          Einzelvideos
        </button>
      </div>
      {tab === "series" ? <SeriesView /> : <SingleProductions />}
    </>
  );
}

/** Single videos: script, voice, own pictures and subtitles into a 9:16 video. */
function SingleProductions() {
  const { user } = useAuth();
  const canEdit = hasRole(user?.role, "operator");
  const [projects, setProjects] = useState<ContentProject[]>([]);
  const [productions, setProductions] = useState<Production[] | null>(null);
  const [selected, setSelected] = useState<number | null>(null);
  const [images, setImages] = useState<LibraryItem[]>([]);
  const [error, setError] = useState<string | null>(null);

  const load = useCallback(() => {
    api
      .productions()
      .then((all) => {
        setProductions(all);
        setSelected((cur) => cur ?? all[0]?.id ?? null);
      })
      .catch((e: Error) => setError(e.message));
  }, []);

  useEffect(() => {
    api
      .projects()
      .then((all) => setProjects(all.filter((p) => p.status !== "archived")))
      .catch((e: Error) => setError(e.message));
  }, []);
  useEffect(load, [load]);

  const current = productions?.find((p) => p.id === selected) ?? null;
  const currentProject = current?.project_id;

  useEffect(() => {
    if (currentProject === undefined) return;
    api
      .library({ projectId: currentProject, kind: "image", status: "ready" })
      .then(setImages)
      .catch(() => setImages([]));
  }, [currentProject]);

  const running = productions?.some((p) => p.status === "queued" || p.status === "rendering");
  useEffect(() => {
    if (!running) return;
    const t = setInterval(load, 3000);
    return () => clearInterval(t);
  }, [running, load]);

  function saved(p: Production) {
    setError(null);
    setProductions((all) => (all ? all.map((x) => (x.id === p.id ? p : x)) : [p]));
  }

  return (
    <>
      <ErrorText error={error} />
      <div className="chat-layout">
        <div className="side-stack">
          {current ? (
            <Editor
              production={current}
              images={images}
              canEdit={canEdit}
              onSaved={saved}
              onCreated={(p) => {
                setError(null);
                setProductions((all) => [p, ...(all ?? [])]);
                setSelected(p.id);
              }}
              onError={setError}
            />
          ) : (
            <p className="muted">Noch keine Produktion. Lege rechts eine an.</p>
          )}
        </div>
        <div className="side-stack">
          {canEdit && (
            <NewProduction
              projects={projects}
              onCreated={(p) => {
                setError(null);
                setProductions((all) => [p, ...(all ?? [])]);
                setSelected(p.id);
              }}
              onError={setError}
            />
          )}
          <Section title="Produktionen">
            {productions && productions.length === 0 && <p className="muted small">Noch keine.</p>}
            <ul className="feed">
              {productions?.map((p) => {
                const [label, tone] = STATUS[p.status];
                return (
                  <li key={p.id}>
                    <button
                      type="button"
                      className={`prod-pick${p.id === selected ? " is-active" : ""}`}
                      onClick={() => setSelected(p.id)}
                    >
                      <span className="feed-title">{p.title}</span>
                      <span className="muted small">
                        {p.project} · <Badge tone={tone}>{label}</Badge>
                        {p.autopilot && (
                          <>
                            {" "}
                            <Badge tone="info">Autopilot</Badge>
                          </>
                        )}
                      </span>
                    </button>
                  </li>
                );
              })}
            </ul>
          </Section>
        </div>
      </div>
    </>
  );
}
