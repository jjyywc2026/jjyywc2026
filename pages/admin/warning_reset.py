# pages/admin/warning_reset.py
"""reset_warning 远程命令的公共实现。

监控端（sever_check.py）的约定：
- command: 'reset_warning'（整机） / 'reset_warning:N'（只清 uid=N）
- created_at 必须是本地时间 UTC+8 的 'YYYY-MM-DD HH:MM:SS'，用 Turso 的 datetime('now')（UTC）
  会慢 8 小时，监控端会直接判成过期作废
- processed=0 待执行，1 已处理，3 超期作废；执行结果写在同一条记录的 result
- 真正生效的证据是 monitor_events 里新增一条 event_type='warning_reset' 的事件
  （current_user_id：-1=整机，N=指定 uid）

今日警告次数口径（与监控端 _cloud_daily_warn、APP 规格一致）：
- 基线只认当天的 warning_reset，范围 current_user_id IN (-1, uid)（不加 machine_id 条件，
  监控端本身也没有机器条件，加了会和它显示的数字对不上）
- 累计 = 起点当天 0 点之后、且严格大于基线的 warning_notice 条数（含关机那条 warning_count=0 的）
- 剩余警告次数不要用 15 减累计去算，取最近一条 warning_notice / warning_restore 的 warning_count
"""
import asyncio
import datetime

RECEIPT_TIMEOUT = 300      # 监控端只接受 5 分钟内的命令
RECEIPT_INTERVAL = 10      # 轮询间隔


def now_local_str():
    return datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')


def build_command(scope_uid):
    if scope_uid is None:
        return 'reset_warning'
    return f'reset_warning:{int(scope_uid)}'


def scope_label(scope_uid):
    if scope_uid is None:
        return '整机（不区分用户）'
    if int(scope_uid) == 0:
        return '未登录桶（uid=0）'
    return f'uid={scope_uid}'


def insert_command(db, machine_id, scope_uid):
    """写入 control_commands，返回 (command, created_at, cmd_id)。失败抛异常。"""
    cmd = build_command(scope_uid)
    created = now_local_str()
    data = db.execute(
        "INSERT INTO control_commands (command, created_at, processed, user_id, machine_id) "
        "VALUES (?, ?, 0, 0, ?)", (cmd, created, machine_id))
    cmd_id = None
    try:
        cmd_id = data["results"][0]["response"]["result"].get("last_insert_rowid")
    except Exception:
        cmd_id = None
    if not cmd_id:
        row = db.fetch_one(
            "SELECT MAX(id) AS id FROM control_commands "
            "WHERE command=? AND created_at=? AND machine_id=?",
            (cmd, created, machine_id)) or {}
        cmd_id = row.get('id')
    return cmd, created, cmd_id


def event_floor(created):
    """事件查询下界：命令创建时间 - 60 秒（容忍监控端与本机的少量时钟偏差）"""
    try:
        dt = datetime.datetime.strptime(created, "%Y-%m-%d %H:%M:%S")
        return (dt - datetime.timedelta(seconds=60)).strftime("%Y-%m-%d %H:%M:%S")
    except Exception:
        return str(created)[:10] + " 00:00:00"


def poll_once(db, cmd_id, machine_id, floor, scope_uid=None):
    row = db.fetch_one(
        "SELECT processed, result, processed_at FROM control_commands WHERE id=?",
        [cmd_id]) or {}
    try:
        sql = ("SELECT machine_id, created_at, current_user_id, message FROM monitor_events "
               "WHERE event_type='warning_reset' ")
        params = []
        if machine_id:
            sql += "AND machine_id=? "
            params.append(machine_id)
        sql += "AND created_at >= ? "
        params.append(floor)
        # 只取会影响本次范围的事件：整机只认 -1；指定 uid 认 -1 和该 uid
        if scope_uid is None:
            sql += "AND current_user_id = -1 "
        else:
            sql += "AND current_user_id IN (-1, ?) "
            params.append(int(scope_uid))
        sql += "ORDER BY created_at DESC LIMIT 1"
        ev = db.fetch_one(sql, params)
    except Exception:
        ev = None
    return row, ev


async def wait_receipt(db, cmd_id, machine_id, created, scope_uid,
                       timeout=RECEIPT_TIMEOUT, interval=RECEIPT_INTERVAL, on_tick=None):
    """轮询回执，返回 dict：

    status: ok / fake / expired / timeout
      ok       已执行且事件表有对应的 warning_reset（base 为计数起点）
      fake     processed=1 但没有事件 —— 旧版监控端"假成功"
      expired  processed=3 超期作废
      timeout  5 分钟没有回执 —— 未送达（离线/关机）
    """
    floor = event_floor(created)
    deadline = datetime.datetime.now() + datetime.timedelta(seconds=timeout)
    final = None
    waited = 0
    while datetime.datetime.now() < deadline:
        await asyncio.sleep(interval)
        waited += interval
        try:
            row, ev = await asyncio.to_thread(
                poll_once, db, cmd_id, machine_id, floor, scope_uid)
        except Exception:
            continue
        if on_tick:
            try:
                on_tick(waited, row)
            except Exception:
                pass
        try:
            processed = int(row.get('processed') or 0)
        except (TypeError, ValueError):
            processed = 0
        if processed in (1, 3):
            final = (processed, row.get('result') or '', ev, row.get('processed_at') or '')
            break

    if final is None:
        return {'status': 'timeout', 'result': '', 'base': '', 'ev_uid': None,
                'ev_machine': '', 'processed_at': '', 'waited': waited}

    processed, result_text, ev, processed_at = final
    base = str((ev or {}).get('created_at', ''))[:19]
    ev_machine = str((ev or {}).get('machine_id', '') or '')
    try:
        ev_uid = int((ev or {}).get('current_user_id'))
    except (TypeError, ValueError):
        ev_uid = None
    if processed == 3:
        return {'status': 'expired', 'result': result_text, 'base': '', 'ev_uid': ev_uid,
                'ev_machine': ev_machine, 'processed_at': processed_at, 'waited': waited}

    scope_match = False
    if ev and base:
        scope_match = (ev_uid == -1) if scope_uid is None else (ev_uid in (-1, scope_uid))
    if scope_match:
        return {'status': 'ok', 'result': result_text, 'base': base, 'ev_uid': ev_uid,
                'ev_machine': ev_machine, 'processed_at': processed_at, 'waited': waited}
    return {'status': 'fake', 'result': result_text, 'base': '', 'ev_uid': ev_uid,
            'ev_machine': ev_machine, 'processed_at': processed_at, 'waited': waited}


def warn_stats(uid, warn_resets, warn_notices, today_start):
    """返回 (今日警告次数, 生效基线 or None)

    入参 warn_resets / warn_notices 应是"今天"的记录（页面已按 substr(created_at,1,10) 过滤）。
    基线：当天、current_user_id IN (-1, uid) 的 warning_reset 里 created_at 最大的一条。
    计数：current_user_id=uid、created_at>=今天0点、且严格大于基线的 warning_notice 条数。
    不加 machine_id 条件 —— 监控端就是只按 uid 统计。
    """
    base = None
    try:
        uid_int = int(uid or 0)
    except (TypeError, ValueError):
        uid_int = 0
    for wr in warn_resets or []:
        try:
            wr_uid = int(wr.get('current_user_id'))
        except (TypeError, ValueError):
            continue
        if wr_uid != -1 and wr_uid != uid_int:
            continue
        ca = str(wr.get('created_at', ''))[:19]
        if ca and ca >= today_start and (base is None or ca > base):
            base = ca
    count = 0
    for wn in warn_notices or []:
        try:
            if int(wn.get('current_user_id') or 0) != uid_int:
                continue
        except (TypeError, ValueError):
            continue
        ca = str(wn.get('created_at', ''))[:19]
        if ca < today_start:
            continue
        if base and ca <= base:
            continue
        count += 1
    return count, base


def load_warn_context(db, machine_id, uid):
    """查该 uid 的今日警告信息，返回 (次数, 基线, 该机是否出现过 warning_reset)。

    查询失败直接抛异常，调用方显示"无记录"，不允许用 0 冒充。
    """
    today = datetime.datetime.now().strftime('%Y-%m-%d')
    today_start = today + ' 00:00:00'
    try:
        uid_int = int(uid or 0)
    except (TypeError, ValueError):
        uid_int = 0
    base_row = db.fetch_one(
        "SELECT MAX(created_at) AS base FROM monitor_events "
        "WHERE event_type='warning_reset' AND current_user_id IN (-1, ?) "
        "AND substr(created_at,1,10)=?", [uid_int, today]) or {}
    base = str(base_row.get('base') or '')[:19] or None
    cnt_row = db.fetch_one(
        "SELECT COUNT(*) AS c FROM monitor_events "
        "WHERE event_type='warning_notice' AND current_user_id=? "
        "AND created_at >= ? "
        "AND created_at > COALESCE(?, '1970-01-01 00:00:00')",
        [uid_int, today_start, base]) or {}
    try:
        count = int(cnt_row.get('c') or 0)
    except (TypeError, ValueError):
        count = 0
    has_row = db.fetch_one(
        "SELECT COUNT(*) AS c FROM monitor_events "
        "WHERE event_type='warning_reset' AND machine_id=?", [machine_id]) or {}
    try:
        has_reset = int(has_row.get('c') or 0) > 0
    except (TypeError, ValueError):
        has_reset = False
    return count, base, has_reset
