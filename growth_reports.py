"""Read-only, admin-only reports over completed daily snapshots."""
from datetime import date, timedelta
from flask import request, render_template, jsonify
from sqlalchemy.orm import aliased

METRICS = [('power', 'Сила'), ('defense', 'Защита'), ('agility', 'Ловкость'),
           ('mastery', 'Мастерство'), ('vitality', 'Живучесть'),
           ('stat_sum', 'Сумма статов'), ('glory', 'Слава')]


def register_growth_reports(app, db, Snapshot, completed_dates, local_date, require_admin):
    def fmt(value, signed=False):
        if value is None:
            return '—'
        return (('+' if value > 0 and signed else '') + f'{value:,}').replace(',', ' ')

    @app.get('/admin/growth-report/names')
    def growth_report_names():
        denied = require_admin()
        if denied is not None:
            return denied
        kind = request.args.get('kind', 'nickname')
        if kind not in ('nickname', 'clan', 'brotherhood'):
            return jsonify([]), 400
        dates = completed_dates()
        if not dates:
            return jsonify([])
        column = getattr(Snapshot, kind)
        # Names come from the same end-of-period roster as the report.
        try:
            end = date.fromisoformat(request.args.get('end', ''))
            candidates = [d for d in dates if local_date(d) <= end]
        except ValueError:
            candidates = dates
        if not candidates:
            return jsonify([])
        query = db.session.query(column).filter(Snapshot.batch_at == max(candidates), column.isnot(None), column != '')
        term = request.args.get('q', '').strip()[:160]
        if term:
            query = query.filter(column.icontains(term, autoescape=True))
        return jsonify([row[0] for row in query.distinct().order_by(column).limit(40)])

    @app.get('/admin/growth-report')
    def growth_report():
        denied = require_admin()
        if denied is not None:
            return denied
        today = date.today()
        dates = sorted(completed_dates())
        if dates:
            today = local_date(dates[-1])
        kind = request.args.get('kind', 'nickname')
        name = request.args.get('name', '').strip()[:160]
        start = request.args.get('start', (today - timedelta(days=7)).isoformat())
        end = request.args.get('end', today.isoformat())
        rows, daily, totals = [], [], {}
        error, actual, missing = None, None, 0
        if request.args.get('generate'):
            try:
                if kind not in ('nickname', 'clan', 'brotherhood'):
                    raise ValueError('Выберите игрока, клан или братство.')
                begin, finish = date.fromisoformat(start), date.fromisoformat(end)
                if begin >= finish:
                    raise ValueError('Дата окончания должна быть позже даты начала.')
                if not name:
                    raise ValueError('Введите название или ник.')
                selected = [d for d in dates if begin <= local_date(d) <= finish]
                if len(selected) < 2:
                    raise ValueError('В выбранном периоде нужно минимум два завершённых дневных снимка.')
                first, last = selected[0], selected[-1]
                actual = (local_date(first).strftime('%d.%m.%Y'), local_date(last).strftime('%d.%m.%Y'))
                before = aliased(Snapshot)
                # Membership at the final snapshot. Missing baseline is never treated as zero.
                pairs = (db.session.query(Snapshot, before)
                         .outerjoin(before, (before.player_id == Snapshot.player_id) & (before.batch_at == first))
                         .filter(Snapshot.batch_at == last, getattr(Snapshot, kind) == name).all())
                if not pairs:
                    raise ValueError('Не найдено. Выберите точное название из подсказок.')
                for after, prior in pairs:
                    values = {}
                    for field, _ in METRICS:
                        a, b = getattr(prior, field) if prior else None, getattr(after, field)
                        values[field] = (a, b, b - a if a is not None and b is not None else None)
                    if prior is None:
                        missing += 1
                    rows.append(dict(id=after.player_id, name=after.nickname, level=after.level, values=values))
                rows.sort(key=lambda r: (r['values']['stat_sum'][2] is not None, r['values']['stat_sum'][2] or 0, r['name']), reverse=True)
                for field, _ in METRICS:
                    comparable = [r['values'][field] for r in rows if r['values'][field][2] is not None]
                    totals[field] = (sum(v[2] for v in comparable) if comparable else None, len(comparable))
                if kind == 'nickname':
                    ids = [r['id'] for r in rows]
                    history = (Snapshot.query.filter(Snapshot.player_id.in_(ids), Snapshot.batch_at.in_(selected))
                               .order_by(Snapshot.player_id, Snapshot.batch_at).all())
                    previous = {}
                    for snap in history:
                        prior = previous.get(snap.player_id)
                        gains = {f: getattr(snap, f) - getattr(prior, f) if prior is not None and getattr(snap, f) is not None and getattr(prior, f) is not None else None for f, _ in METRICS}
                        daily.append(dict(name=snap.nickname, day=local_date(snap.batch_at).strftime('%d.%m.%Y'), gains=gains))
                        previous[snap.player_id] = snap
            except ValueError as exc:
                error = str(exc)
        return render_template('growth_report.html', kind=kind, name=name, start=start, end=end,
                               rows=rows, daily=daily, totals=totals, metrics=METRICS,
                               error=error, actual=actual, missing=missing, fmt=fmt)
