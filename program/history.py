"""Record successful board mutations, including bulk updates and renumbering."""
import json
from functools import wraps

from django.db import transaction
from django.shortcuts import get_object_or_404

from .models import AnnualMeeting, Author, Presentation, Session, SessionChair, Venue, WorkHistory


def snapshot(meeting_id):
    queries = (
        (AnnualMeeting, {'pk': meeting_id}),
        (Venue, {'annual_meeting_id': meeting_id}),
        (Session, {'annual_meeting_id': meeting_id}),
        (Presentation, {'annual_meeting_id': meeting_id}),
        (SessionChair, {'session__annual_meeting_id': meeting_id}),
        (Author, {'presentation__annual_meeting_id': meeting_id}),
    )
    result = {}
    references = []
    for model, filters in queries:
        fields = [field for field in model._meta.concrete_fields if not field.primary_key]
        for row in model.objects.filter(**filters).values():
            label = row.get('name') or row.get('title') or row.get('family_name') or ''
            if model is Presentation:
                label = f'{row["submission_number"]} {label}'
            state = {
                'target': f'{model._meta.verbose_name} #{row["id"]} {label}',
                'fields': {field.name: {
                    'label': str(field.verbose_name),
                    'value': str(row[field.attname]) if row[field.attname] is not None else '',
                } for field in fields},
            }
            result[(model._meta.label, row['id'])] = state
            for field in fields:
                value = row[field.attname]
                item = state['fields'][field.name]
                item['display'] = item['value']
                if field.choices:
                    item['display'] = str(dict(field.flatchoices).get(value, item['value']))
                elif isinstance(value, bool):
                    item['display'] = 'はい' if value else 'いいえ'
                if field.is_relation and value is not None:
                    references.append((item, (field.related_model._meta.label, value)))
    for item, key in references:
        if key in result:
            item['display'] = result[key]['target']
    return result


def changes_between(before, after):
    changes = []
    for key in sorted(before.keys() | after.keys()):
        old, new = before.get(key), after.get(key)
        if old == new:
            continue
        old_fields = old['fields'] if old else {}
        new_fields = new['fields'] if new else {}
        fields = []
        for name in sorted(old_fields.keys() | new_fields.keys()):
            previous, current = old_fields.get(name), new_fields.get(name)
            if previous is None or current is None or previous['value'] != current['value']:
                fields.append({
                    'label': (current or previous)['label'],
                    'before': previous['display'] if previous else '',
                    'after': current['display'] if current else '',
                })
        if not fields:
            continue
        changes.append({'target': (new or old)['target'],
                        'operation': '作成' if old is None else ('削除' if new is None else '変更'),
                        'fields': fields})
    return changes


def record_work(action):
    """Persist the mutation and its history in the same transaction.

    The meeting lock serializes audited board writes so concurrent board requests
    cannot attribute another user's changes to the current request.
    """
    def decorate(view):
        @wraps(view)
        def wrapped(request, *args, **kwargs):
            if request.method != 'POST':
                return view(request, *args, **kwargs)
            with transaction.atomic():
                if 'year' in kwargs:
                    meeting_id = get_object_or_404(AnnualMeeting, start_date__year=kwargs['year']).pk
                elif 'presentation_id' in kwargs:
                    meeting_id = get_object_or_404(Presentation, pk=kwargs['presentation_id']).annual_meeting_id
                elif 'session_id' in kwargs:
                    meeting_id = get_object_or_404(Session, pk=kwargs['session_id']).annual_meeting_id
                else:
                    # JSON move requests validate their own payload in the view.
                    try:
                        payload = json.loads(request.body)
                        talk = Presentation.objects.filter(pk=int(payload['presentation_id'])).first()
                    except (ValueError, TypeError, KeyError):
                        talk = None
                    if talk is None:
                        return view(request, *args, **kwargs)
                    meeting_id = talk.annual_meeting_id
                if meeting_id is not None:
                    AnnualMeeting.objects.select_for_update().get(pk=meeting_id)
                before = snapshot(meeting_id)
                response = view(request, *args, **kwargs)
                if response.status_code < 400:
                    changes = changes_between(before, snapshot(meeting_id))
                    if changes:
                        WorkHistory.objects.create(
                            annual_meeting_id=meeting_id, actor=request.user,
                            actor_name=request.user.get_username(), action=action, changes=changes)
                else:
                    transaction.set_rollback(True)
                return response
        return wrapped
    return decorate
