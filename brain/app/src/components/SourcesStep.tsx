// Шаг 2 «Источники»: карточка на источник — переключатель, что найдено на компьютере, поля и проверка.
// Первый запуск: переключатели копятся до «Готово», источник с полями сохраняется «Проверить».
// «Настройки» потом: каждое изменение сохраняется сразу.
import { useState } from "react";
import { Switch } from "glisse";
import { api, type Check, type SetupField, type SetupSource, type SourcePayload } from "../api";
import { plural } from "../format";
import { CheckResult, SavedSecret, SetupStep } from "./SetupParts";

const hasBody = (s: SetupSource) => s.fields.length > 0 || !!s.help;
const filled = (f: SetupField) => (Array.isArray(f.value) ? f.value.length > 0 : !!f.value);

// Источник можно забирать: обязательные поля заполнены и секреты лежат в связке ключей.
export function ready(s: SetupSource): boolean {
  return s.fields.every((f) => (f.kind === "secret" ? !!f.saved : !f.required || filled(f)));
}

function SourceCard({ source, on, first, onToggle, onSaved }: {
  source: SetupSource; on: boolean; first: boolean;
  onToggle: (on: boolean) => void; onSaved: (source: SetupSource) => void;
}) {
  const [open, setOpen] = useState(false);
  const [draft, setDraft] = useState<Record<string, string>>(() => Object.fromEntries(source.fields
    .filter((f) => f.kind !== "secret")
    .map((f) => [f.key, Array.isArray(f.value) ? f.value.join(f.kind === "paths" ? "\n" : ", ") : f.value ?? ""])));
  const [secrets, setSecrets] = useState<Record<string, string>>({});
  const [replace, setReplace] = useState<Record<string, boolean>>({});
  const [check, setCheck] = useState<Check | null>(null);
  const [busy, setBusy] = useState(false);
  const body = hasBody(source);

  const send = async (payload: SourcePayload) => {
    setBusy(true);
    try {
      const result = await api.setupSource(source.source, payload);
      setCheck(result.check);
      setSecrets({});
      setReplace({});
      onSaved(result.source);
    } catch (e) {
      setCheck({ ok: false, text: (e as Error).message });
    } finally {
      setBusy(false);
    }
  };
  const verify = (force = false) => {
    const typed = Object.fromEntries(Object.entries(secrets).filter(([, v]) => v.trim()));
    void send({ enabled: true, fields: draft, secrets: typed, force });
  };
  const pick = async (key: string, kind: "file" | "folder") => {
    setBusy(true);
    try {
      const { path } = await api.pickDocumentPath(kind);
      if (path) setDraft((previous) => {
        const selected = (previous[key] || "").split("\n").filter(Boolean);
        return { ...previous, [key]: [...new Set([...selected, path])].join("\n") };
      });
    } catch (e) {
      setCheck({ ok: false, text: (e as Error).message });
    } finally {
      setBusy(false);
    }
  };
  const toggle = (next: boolean) => {
    onToggle(next);
    setOpen(next && body);
    setCheck(null);
    // Источник без полей в «Настройках» включается и проверяется сразу; выключение сохраняется всегда сразу.
    if (!first && (!next || source.fields.length === 0)) void send({ enabled: next });
  };

  const status = source.detect
    ? <span className="d found">{source.detect}</span>
    : <span className={`d${source.need === "не найдено" ? "" : " need"}`}>{source.need === "не найдено" ? "не найдено на этом компьютере" : source.need}</span>;

  return (
    <div className={`su-src${on ? " on" : ""}${open ? " open" : ""}`} data-src={source.source}>
      <div className="su-src-head">
        <Switch aria-label={source.title} checked={on} onCheckedChange={toggle} />
        <div><div className="t">{source.title}</div>{status}</div>
        <span className="sp" />
        {on && body && !open && (
          <button className="btn ghost sm" type="button" onClick={() => setOpen(true)}>
            {check?.ok ? "✓ проверено" : ready(source) || source.fields.length === 0 ? "Подробнее" : "Настроить"}
          </button>
        )}
      </div>
      {open && (
        <div className="su-src-body">
          {source.help && <p className="su-howto">{source.help}</p>}
          {source.fields.map((f) => {
            const id = `f-${source.source}-${f.key}`;
            if (f.kind === "paths") {
              return (
                <div className="su-field" key={f.key}>
                  <label htmlFor={id}>{f.label}</label>
                  <textarea id={id} className="su-inp mono" rows={4} spellCheck={false} value={draft[f.key] ?? ""}
                    onChange={(e) => setDraft({ ...draft, [f.key]: e.target.value })} />
                  <div className="su-row">
                    <button className="btn ghost sm" type="button" disabled={busy} onClick={() => void pick(f.key, "file")}>Выбрать файл</button>
                    <button className="btn ghost sm" type="button" disabled={busy} onClick={() => void pick(f.key, "folder")}>Выбрать папку</button>
                  </div>
                  <small>{f.help}</small>
                </div>
              );
            }
            if (f.kind === "secret") {
              return (
                <div className="su-field" key={f.key}>
                  <label htmlFor={id}>{f.label}</label>
                  {f.saved && !replace[f.key] ? (
                    <SavedSecret text="сохранён в связке ключей" onReplace={() => setReplace({ ...replace, [f.key]: true })} />
                  ) : (
                    <input id={id} className="su-inp mono" type="password" autoComplete="off" value={secrets[f.key] ?? ""}
                      onChange={(e) => setSecrets({ ...secrets, [f.key]: e.target.value })} />
                  )}
                  {f.help && <small>{f.help}</small>}
                </div>
              );
            }
            return (
              <div className="su-field" key={f.key}>
                <label htmlFor={id}>{f.label}{f.required ? "" : " · необязательно"}</label>
                <input id={id} className={`su-inp${f.kind === "list" ? " mono" : ""}`} value={draft[f.key] ?? ""}
                  onChange={(e) => setDraft({ ...draft, [f.key]: e.target.value })} />
                {f.help && <small>{f.help}</small>}
              </div>
            );
          })}
          <div className="su-row">
            {(source.fields.length > 0 || !first) && (
              <button className="btn" type="button" disabled={busy} onClick={() => verify()}>{busy ? "Проверяю…" : "Проверить"}</button>
            )}
            <button className="btn ghost" type="button" onClick={() => setOpen(false)}>Свернуть</button>
          </div>
          {source.scan?.at && (
            <details className="su-howto">
              <summary>Последний сбор · {new Date(source.scan.at).toLocaleString()}</summary>
              <div>Файлов с выбранными расширениями: {source.scan.candidates}</div>
              {Object.entries(source.scan.skipped).map(([reason, count]) => <div key={reason}>{reason}: {count}</div>)}
              {source.scan.examples.map(({ path, reason }, index) => <div key={index}><code>{path}</code> · {reason}</div>)}
            </details>
          )}
          <CheckResult check={check} actions={<>
            <button type="button" onClick={() => verify()}>Повторить</button>
            <button type="button" onClick={() => verify(true)}>Включить всё равно</button>
          </>} />
        </div>
      )}
    </div>
  );
}

export function SourcesStep({ sources, on, first, onToggle, onSaved }: {
  sources: SetupSource[]; on: Record<string, boolean>; first: boolean;
  onToggle: (name: string, on: boolean) => void; onSaved: (source: SetupSource) => void;
}) {
  const count = sources.filter((s) => on[s.source] && ready(s)).length;
  return (
    <SetupStep n={2} id="s-src" title="Источники" mark={count > 0 ? "done" : "need"}
      lead="Откуда собирать историю. Найденное на этом компьютере уже отмечено. Выключить источник можно в любой момент — собранные записи останутся.">
      <p className="su-count hint">{count ? `${count} ${plural(count, ["источник включён", "источника включено", "источников включено"])}` : "Пока ничего не включено"}</p>
      <div className="su-srcs">
        {sources.map((s) => (
          <SourceCard key={s.source} source={s} on={!!on[s.source]} first={first}
            onToggle={(next) => onToggle(s.source, next)} onSaved={onSaved} />
        ))}
      </div>
    </SetupStep>
  );
}
