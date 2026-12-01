"""Export scheduled timetable sessions without presentation details."""

import json
from datetime import datetime, timedelta

from .models import Session


def export_timetable_json(meeting):
    sessions = (Session.objects.filter(
        annual_meeting=meeting, date__range=(meeting.start_date, meeting.end_date),
        start_time__isnull=False,
    ).exclude(kind=Session.Kind.FACILITY_REPORT)
        .select_related('venue').order_by('date', 'start_time', 'venue__name', 'pk'))
    records = []
    for session in sessions:
        # Match the timetable's duration, including its fallback for empty slots.
        duration = session.slot_minutes() or 30
        end = datetime.combine(session.date, session.start_time) + timedelta(minutes=duration)
        records.append({
            'date': session.date.isoformat(),
            'start_time': session.start_time.strftime('%H:%M'),
            'end_time': end.strftime('%H:%M'),
            'session': session.name,
            'session_code': session.code or '',
            'kind': session.kind,
            'room': session.venue.name if session.venue else None,
        })
    return json.dumps(records, ensure_ascii=False, indent=2) + '\n'
