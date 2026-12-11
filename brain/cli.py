"""Командная строка: brain sync | search | recent | project | overview | topic | topics | knowledge | fact | show | status | summarize | mcp | serve | autostart | update."""
from __future__ import annotations

import argparse
import json
import sys
from typing import List, Optional

from . import config, connectors, consolidate, context, db, facts, health, pages, projects, render, status, summarize
from . import search as search_mod
from . import sync as sync_mod
from .timeutil import age_days, now_iso


def cmd_sync(args, cfg) -> int:
    if cfg.get("vault"):
        from . import vault
        vault.run(cfg, source=args.source, rescan=args.rescan)
        return 0
    conn = db.connect(cfg["db_path"])
    rep = status.Reporter(cfg, conn)
    rep.update(state="sync", last_sync_at=rep.data["started_at"])
    print(f"=== sync {rep.data['started_at']}")
    try:
        totals = sync_mod.sync(cfg, conn, only=args.source, rescan=args.rescan)
        # Сводку обновляем сразу: пересказ идёт минутами, а новые и удалённые записи уже в базе.
        rep.update(last_sync=totals, **status.snapshot(conn))
        if not args.no_summarize:
            result = summarize.summarize_pending(conn, cfg, limit=args.limit, on_progress=rep.progress)
            rep.update(last_summarize=dict(zip(("done", "failed"), result)) if result else None)
            if cfg["knowledge"]["enabled"]:
                consolidate.run(conn, cfg)
    except Exception as exc:
        rep.finish(error=str(exc))
        raise
    rep.finish()
    return 0


def cmd_summarize(args, cfg) -> int:
    conn = db.connect(cfg["db_path"])
    rep = status.Reporter(cfg, conn)
    try:
        result = summarize.summarize_pending(conn, cfg, limit=args.limit, on_progress=rep.progress)
    except Exception as exc:
        rep.finish(error=str(exc))
        raise
    rep.update(last_summarize=dict(zip(("done", "failed"), result)) if result else None)
    rep.finish()
    return 0 if result is not None else 1


def cmd_search(args, cfg) -> int:
    conn = db.connect(cfg["db_path"])
    extra = {}
    try:
        if args.project:
            extra["project_paths"] = projects.find(conn, args.project)["paths"]
        if args.days is not None:
            extra["days"] = context.int_arg(args.days, "days", 1, None)
    except ValueError as exc:
        print(exc)
        return 1
    results = search_mod.search(conn, args.query, limit=args.n, source=args.source, **extra, **cfg["search"])
    if args.json:
        print(json.dumps(results, ensure_ascii=False, indent=2))
    else:
        print(render.results_text(results) if results else "ничего не найдено")
    return 0


def cmd_recent(args, cfg) -> int:
    try:
        print(context.recent(db.connect(cfg["db_path"]), days=args.days, project=args.project, source=args.source))
    except ValueError as exc:
        print(exc)
        return 1
    return 0


def cmd_project(args, cfg) -> int:
    try:
        print(context.project(db.connect(cfg["db_path"]), args.name))
    except ValueError as exc:
        print(exc)
        return 1
    return 0


def cmd_overview(args, cfg) -> int:
    print(pages.overview(db.connect(cfg["db_path"]), cfg))
    return 0


def cmd_topic(args, cfg) -> int:
    print(pages.topic_page(db.connect(cfg["db_path"]), cfg, args.name))
    return 0


def cmd_topics(args, cfg) -> int:
    conn = db.connect(cfg["db_path"])
    actions = {
        "merge": (facts.merge_topics, "brain topics merge <откуда> <куда>"),
        "parent": (facts.set_parent, "brain topics parent <тема> <родитель> (родитель «-» — снять)"),
        "rename": (facts.rename_topic, "brain topics rename <тема> <новое имя>"),
        "kind": (facts.set_kind, "brain topics kind <тема> <project|person|area|self>"),
    }
    if args.action in actions:
        func, usage = actions[args.action]
        if len(args.names) != 2:
            print(f"нужно два имени: {usage}")
            return 1
        try:
            print(func(conn, args.names[0], args.names[1]))
        except ValueError as exc:
            print(exc)
            return 1
        return 0
    rows = facts.list_topics(conn)
    for t in rows:
        print(f"{'    ' * t['depth']}{t['name']} — {t['kind']}, актуальных фактов {t['active']}; синонимы: {t['aliases']}")
    if not rows:
        print("тем пока нет")
    return 0


def cmd_knowledge(args, cfg) -> int:
    conn = db.connect(cfg["db_path"])
    if args.action == "consolidate":
        return 0 if consolidate.run(conn, cfg) is not None else 1
    if not args.days and not args.ids:
        print("укажи --days N или --ids 1,2,3")
        return 1
    ids = [int(x) for x in args.ids.split(",") if x.strip()] if args.ids else None
    count = facts.mark_for_extraction(conn, days=args.days, ids=ids)
    print(f"отправлено на пересказ с извлечением фактов: {count}. Дальше — brain summarize или brain sync")
    return 0


def cmd_fact(args, cfg) -> int:
    conn = db.connect(cfg["db_path"])
    try:
        if args.action == "drop":
            for fact_id in [x for arg in args.args for x in arg.split(",") if x.strip()]:
                print(facts.set_status(conn, fact_id, "dropped"))
        elif len(args.args) != 2:
            raise ValueError(f"brain fact {args.action} <№> <{'тема' if args.action == 'move' else 'статус'}>")
        elif args.action == "move":
            print(facts.move_fact(conn, args.args[0], args.args[1]))
        else:
            print(facts.set_status(conn, args.args[0], args.args[1]))
    except ValueError as exc:
        print(exc)
        return 1
    return 0


def cmd_show(args, cfg) -> int:
    conn = db.connect(cfg["db_path"])
    row = search_mod.get_record(conn, args.id)
    if row is None:
        print(f"записи {args.id} нет")
        return 1
    print(render.render_record(row, offset=args.offset, max_chars=args.chars))
    return 0


def cmd_status(args, cfg) -> int:
    conn = db.connect(cfg["db_path"])
    print(f"база: {cfg['db_path']}")
    rows = conn.execute(
        """SELECT source, COUNT(*) AS n,
                  SUM(summarized_hash IS NOT NULL AND summarized_hash = content_hash) AS done,
                  MAX(updated_at) AS latest
           FROM records GROUP BY source ORDER BY source"""
    ).fetchall()
    for r in rows:
        print(f"  {render.source_name(r['source'])}: записей {r['n']}, "
              f"с пересказом {r['done']}, последняя от {r['latest']}")
    if not rows:
        print("  записей пока нет — запусти brain sync")
    print("синхронизация:")
    for s in conn.execute("SELECT * FROM sync_state ORDER BY source"):
        stale = s["last_success_at"] is None or age_days(s["last_success_at"]) > 1
        mark = "  ВНИМАНИЕ:" if stale or s["last_error"] else "  "
        print(f"{mark} {s['source']}: последний запуск {s['last_run_at']}, "
              f"последний успешный {s['last_success_at'] or 'не было'}")
        if s["last_error"]:
            print(f"     ошибка: {s['last_error']}")
    for q in health.quiet(conn):
        print(f"  ВНИМАНИЕ: {render.source_name(q['source'])}: новых записей нет {q['silent_days']} дн., "
              f"обычная пауза до {q['usual_days']} дн. — проверь источник")
    llm = cfg["llm"]
    state = f"{llm['model']} через {llm['base_url']}" if summarize.configured(llm) else "модель не настроена"
    print(f"пересказ: {state}; в очереди {summarize.pending_count(conn)}")
    return 0


def cmd_dashboard(args, cfg) -> int:
    from . import dashboard
    path = dashboard.build(db.connect(cfg["db_path"]), cfg)
    print(path)
    if args.open:
        import subprocess
        subprocess.run(["/usr/bin/open", str(path)], check=False)
    return 0


def cmd_serve(args, cfg) -> int:
    from . import server
    return server.serve(cfg, port=args.port, open_browser=args.open, dev=args.dev)


def cmd_mcp(args, cfg) -> int:
    from . import mcp_server
    mcp_server.main()
    return 0


def cmd_model(args, cfg) -> int:
    from . import llm_settings
    try:
        if args.action == "show":
            result = llm_settings.describe()
        else:
            payload = json.loads(sys.stdin.read(65537))
            if not isinstance(payload, dict):
                raise ValueError("Ожидается JSON-объект настроек.")
            result = llm_settings.models(payload) if args.action == "models" else llm_settings.save(payload)
        print(json.dumps(result, ensure_ascii=False))
        return 0
    except (ValueError, OSError, RuntimeError) as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False))
        return 1


def cmd_autostart(args, cfg) -> int:
    from . import autostart
    try:
        print({"on": autostart.enable, "off": autostart.disable, "status": autostart.status}[args.action]())
    except RuntimeError as exc:
        print(f"Не получилось: {exc}")
        return 1
    return 0


def cmd_update(args, cfg) -> int:
    import subprocess
    from . import autostart
    root = config.ROOT
    if not (root / ".git").exists():
        print(f"{root} поставлен не через git: обнови его командой установки из README.")
        return 1
    out = subprocess.run(["git", "-C", str(root), "pull", "--ff-only"], capture_output=True, text=True)
    print((out.stdout + out.stderr).strip())
    if out.returncode != 0:
        print("Не обновилось: в папке есть свои правки или ветка разошлась. Данные не тронуты.")
        return 1
    problem = False
    try:
        if autostart.enabled():
            autostart.enable(root)  # пути могли поменяться вместе с кодом
    except RuntimeError as exc:
        problem = True
        print(f"Код обновлён, но автозапуск не переустановился: {exc}\n"
              "Включи его заново командой: brain autostart on")
    _stop_old_server(cfg)
    print("Готово. Перезапусти Claude Code, Codex и другие MCP-клиенты, чтобы они подхватили новые инструменты.")
    return 1 if problem else 0


def _stop_old_server(cfg, kill=None) -> None:
    """Панель, запущенная до обновления, работает на старом коде: останавливаем её (SIGTERM — штатное завершение)."""
    import os
    import signal
    from . import server
    running = server.read_state(cfg)  # только живой сервер brain: pid проверен через /api/ping
    if not running or running["pid"] == os.getpid():
        return
    try:
        (kill or os.kill)(running["pid"], signal.SIGTERM)
    except OSError:
        return
    print("Панель работала на старом коде — остановил её. Открой заново: brain serve --open")


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="brain", description="Второй мозг: поиск по прошлой работе — "
                                                          "разговорам с ИИ и подключённым источникам")
    sub = p.add_subparsers(dest="command")

    s = sub.add_parser("sync", help="забрать новое из источников и пересказать")
    s.add_argument("--source", help="только один источник: " + ", ".join(connectors.ALL))
    s.add_argument("--no-summarize", action="store_true", help="без пересказа")
    s.add_argument("--rescan", action="store_true",
                   help="забрать всё заново: файлы — целиком, API-источники — с начала (после правки коннектора)")
    s.add_argument("--limit", type=int, help="сколько записей пересказать за запуск")
    s.set_defaults(func=cmd_sync)

    s = sub.add_parser("summarize", help="пересказать записи из очереди")
    s.add_argument("--limit", type=int)
    s.set_defaults(func=cmd_summarize)

    s = sub.add_parser("search", help="поиск")
    s.add_argument("query")
    s.add_argument("-n", type=int, default=8, help="сколько результатов")
    s.add_argument("--source", help=", ".join(connectors.source_names()))
    s.add_argument("--json", action="store_true")
    s.add_argument("--project", help="только в проекте: имя, часть имени или путь")
    s.add_argument("--days", type=int, help="только записи не старше стольких дней")
    s.set_defaults(func=cmd_search)

    s = sub.add_parser("recent", help="что нового за последние дни, по проектам")
    s.add_argument("--days", type=int, default=3, help="сколько дней, от 1 до 30")
    s.add_argument("--project", help="только проект: имя, часть имени или путь")
    s.add_argument("--source", help=", ".join(connectors.source_names()))
    s.set_defaults(func=cmd_recent)

    s = sub.add_parser("project", help="список проектов или карточка проекта")
    s.add_argument("name", nargs="?", help="имя проекта, часть имени или путь")
    s.set_defaults(func=cmd_project)

    s = sub.add_parser("overview", help="что верно сейчас: обзор из фактов")
    s.set_defaults(func=cmd_overview)

    s = sub.add_parser("topic", help="страница темы: факты, история, записи")
    s.add_argument("name", help="имя темы или синоним")
    s.set_defaults(func=cmd_topic)

    s = sub.add_parser("topics", help="темы деревом; merge <откуда> <куда> — слить, parent <тема> <родитель> — "
                                      "сделать частью, rename <тема> <имя> — переименовать, kind <тема> <вид> — сменить вид")
    s.add_argument("action", nargs="?", choices=("merge", "parent", "rename", "kind"))
    s.add_argument("names", nargs="*")
    s.set_defaults(func=cmd_topics)

    s = sub.add_parser("knowledge", help="слой «Сейчас»: consolidate — свести очередь, backfill — извлечь из старых записей")
    s.add_argument("action", choices=("consolidate", "backfill"))
    s.add_argument("--days", type=int, help="backfill: записи не старше стольких дней")
    s.add_argument("--ids", help="backfill: номера записей через запятую")
    s.set_defaults(func=cmd_knowledge)

    s = sub.add_parser("fact", help="move <№> <тема> — перенести факт; status <№> <done|cancelled|wrong|dropped> — "
                                     "сменить статус; drop <№> [<№> …] — убрать как шум")
    s.add_argument("action", choices=("move", "status", "drop"))
    s.add_argument("args", nargs="+")
    s.set_defaults(func=cmd_fact)

    s = sub.add_parser("show", help="показать запись целиком")
    s.add_argument("id", type=int)
    s.add_argument("--offset", type=int, default=0)
    s.add_argument("--chars", type=int, default=20000)
    s.set_defaults(func=cmd_show)

    s = sub.add_parser("status", help="что в базе и живы ли коннекторы")
    s.set_defaults(func=cmd_status)

    s = sub.add_parser("dashboard", help="собрать HTML-панель базы (data/dashboard.html)")
    s.add_argument("--open", action="store_true", help="сразу открыть в браузере")
    s.set_defaults(func=cmd_dashboard)

    s = sub.add_parser("serve", help="запустить панель-приложение: локальный сервер и интерфейс в браузере")
    s.add_argument("--open", action="store_true", help="открыть панель в браузере")
    s.add_argument("--port", type=int, default=8787, help="порт; если занят — следующий свободный")
    s.add_argument("--dev", action="store_true",
                   help="разработка интерфейса: пускать Vite с localhost:5173 без токена")
    s.set_defaults(func=cmd_serve)

    s = sub.add_parser("mcp", help="запустить MCP-сервер (stdio)")
    s.set_defaults(func=cmd_mcp)

    s = sub.add_parser("model", help="модель пересказа: настройки и список моделей (JSON)")
    s.add_argument("action", choices=("show", "models", "save"))
    s.set_defaults(func=cmd_model)

    s = sub.add_parser("autostart", help="фоновая синхронизация каждые 15 минут: on, off, status")
    s.add_argument("action", choices=("on", "off", "status"))
    s.set_defaults(func=cmd_autostart)

    s = sub.add_parser("update", help="обновить второй мозг (git pull) без потери данных")
    s.set_defaults(func=cmd_update)
    return p


def main(argv: Optional[List[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if not getattr(args, "func", None):
        parser.print_help()
        return 1
    return args.func(args, None if args.command == "model" else config.load())


if __name__ == "__main__":
    sys.exit(main())
