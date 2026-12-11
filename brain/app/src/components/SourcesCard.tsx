import type { SourceRow, Sources, Sync } from "../api";
import { dm, hm, n, plural, RECORDS, sourceColor, words } from "../format";

const running = (s: Sync | null) => s?.state === "sync" || s?.state === "summarize";

function syncLabel(run: Sync | null, starting: boolean): string {
  if (run?.state === "summarize" && run.progress) return `Пересказываю ${run.progress.done} из ${run.progress.total}`;
  if (run?.state === "summarize") return "Пересказываю…";
  if (run?.state === "sync" || starting) return "Забираю новое…";
  return "Синхронизировать сейчас";
}

function ago(iso: string): string {
  const days = (Date.now() - new Date(iso).getTime()) / 864e5;
  if (days < 1 / 24) return "только что";
  if (days < 1) return `${Math.round(days * 24)} ч назад`;
  return `${Math.round(days)} дн. назад`;
}

function State({ s }: { s: SourceRow }) {
  if (!s.records && s.hint) return <span className="hintc">{s.hint}</span>;
  if (s.error) return <><span className="pill bad">ошибка</span><span className="msg">{s.error}</span></>;
  if (!s.ran) return <span className="pill">не запускалась</span>;
  const silence = s.silent_days && s.silent_days >= 1
    ? ` · ${s.quiet ? "тихо" : "записей нет"} ${s.silent_days} дн.${s.usual_days ? `, обычно до ${s.usual_days}` : ""}` : "";
  return <><span className="pill ok">работает</span> <span className="muted">{s.last_success ? ago(s.last_success) : ""}{silence}</span></>;
}

// Источники: строка состояния, кнопка синхронизации и таблица по ссылке «Подробно».
export function SourcesCard({ data, run, starting, onSync }: {
  data: Sources; run: Sync | null; starting: boolean; onSync: () => void;
}) {
  const keys = data.items.map((s) => ({ source: s.source }));
  const working = data.items.filter((s) => s.records > 0).length;
  const errors = data.items.filter((s) => s.error);
  const busy = starting || running(run);
  const runs = Math.ceil(data.pending / data.batch_limit);
  const dot = (s: SourceRow) => `dot ${s.error ? "err" : s.records ? "" : "off"}`.trim();
  return (
    <div className="card glass srccard" id="sources">
      <div className="srcsum">
        <div className="sgroup">
          <div className="srcdots">{data.items.map((s) => <span key={s.source} className={dot(s)} title={s.title} />)}</div>
          <span className="txt">
            <b>{working} из {data.items.length}</b> {plural(working, ["источник приносит", "источника приносят", "источников приносят"])} записи
            {errors.length > 0 && <> · <span className="warn">ошибка: {errors.map((s) => s.title).join(", ")}</span></>}
            {" · "}{data.pending ? `в очереди пересказа ${words(data.pending, RECORDS)}` : "очередь пересказа пуста"}
            {run?.errors.filter((item) => item.source === "vault").map((item) => (
              <span className="warn" key={item.error}> · {item.error}</span>
            ))}
            {run?.finished_at && ` · обновлено ${dm(run.finished_at)}, ${hm(run.finished_at)}`}
          </span>
        </div>
        <span className="sp" />
        <button className="btn primary" type="button" id="syncbtn" disabled={busy} onClick={onSync}>{syncLabel(run, starting)}</button>
        <details className="srcdet" id="srcdet">
          <summary>Подробно по источникам</summary>
          <table className="htable">
            <thead><tr><th>Источник</th><th>Состояние</th><th>Записей</th><th className="opt">За неделю</th><th className="opt">Без карточки</th><th className="opt">Ещё идут</th><th className="opt">Пропущено</th></tr></thead>
            <tbody>
              {data.items.map((s) => (
                <tr key={s.source}>
                  <td><span className={dot(s)} style={s.records && !s.error ? { background: sourceColor(keys, s.source) } : undefined} /> {s.title}</td>
                  <td><State s={s} /></td>
                  <td className="num">{n(s.records)}</td>
                  <td className="num opt">{s.week ? `+${n(s.week)}` : "—"}</td>
                  <td className="num opt">{s.nocard ? n(s.nocard) : "—"}</td>
                  <td className="num opt">{s.waiting ? n(s.waiting) : "—"}</td>
                  <td className="num opt">{s.skipped === null ? "—" : n(s.skipped)}</td>
                </tr>
              ))}
            </tbody>
          </table>
          <p className="queue">
            {data.pending
              ? `Без карточки ${words(data.pending, RECORDS)}: их разберут ${runs === 1 ? "на следующей синхронизации" : `ближайшие ${runs} синхронизации`} (до ${data.batch_limit} за раз). `
              : "Очередь пересказа пуста. "}
            В столбце «Ещё идут» показаны файлы, сбор которых источник отложил до окончания разговора.
            В «Пропущено» входят файлы без твоих сообщений и файлы исключённых проектов.
          </p>
        </details>
      </div>
    </div>
  );
}
