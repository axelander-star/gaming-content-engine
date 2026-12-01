"use client";

import { useEffect, useState } from "react";

import { Badge, ErrorText, Section, Switch } from "@/components/ui";
import { api } from "@/lib/api";
import type { PlatformInfo } from "@/lib/types";

/** Switch whole platforms on or off (e.g. Instagram/Facebook after a Meta ban). */
export function PlatformsPanel({ editable }: { editable: boolean }) {
  const [rows, setRows] = useState<PlatformInfo[]>([]);
  const [busy, setBusy] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    api
      .platforms()
      .then(setRows)
      .catch((e: Error) => setError(e.message));
  }, []);

  async function toggle(row: PlatformInfo, enabled: boolean) {
    setBusy(row.code);
    setError(null);
    try {
      setRows(await api.switchPlatform(row.code, enabled));
    } catch (err) {
      setError((err as Error).message);
    } finally {
      setBusy(null);
    }
  }

  return (
    <Section title="Plattformen">
      <p className="muted small">
        Eine abgeschaltete Plattform bekommt keine Videos, keine Posts und keine
        Abfragen mehr. Kanäle und Einstellungen bleiben gespeichert, du kannst
        sie jederzeit wieder einschalten.
      </p>
      <ErrorText error={error} />
      <div className="table-wrap">
        <table>
          <thead>
            <tr>
              <th>Plattform</th>
              <th>Kanäle</th>
              <th>Status</th>
              <th>An/Aus</th>
            </tr>
          </thead>
          <tbody>
            {rows.map((row) => (
              <tr key={row.code}>
                <td>{row.name}</td>
                <td>{row.channels}</td>
                <td>
                  {!row.enabled ? (
                    <Badge tone="neutral">Abgeschaltet</Badge>
                  ) : row.paused ? (
                    <Badge tone="warn">Pausiert</Badge>
                  ) : (
                    <Badge tone="ok">Aktiv</Badge>
                  )}
                </td>
                <td>
                  <Switch
                    checked={row.enabled}
                    disabled={!editable || busy === row.code}
                    label={`${row.name} ein- oder ausschalten`}
                    onChange={(next) => void toggle(row, next)}
                  />
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </Section>
  );
}
