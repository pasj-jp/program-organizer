import json
from io import BytesIO
from unittest.mock import patch
from datetime import date, time
from openpyxl import Workbook, load_workbook
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.test import SimpleTestCase, TestCase
from django.urls import reverse
from .forms import SessionForm
from .models import AnnualMeeting, Presentation, Session, SessionChair, Venue
from .timetable import build_timetable
from .program_excel import HEADERS, import_program, export_program, read_program


class ProgramParsingTests(SimpleTestCase):
    def test_format_classification_preserves_excel_session_name_fallback(self):
        from .program_excel import presentation_kind

        for value, expected in (
            ('口頭発表 [Oral]', Session.Kind.ORAL),
            ('ポスター発表 [Poster]', Session.Kind.POSTER),
            ('施設技術報告ポスター [Status report]', Session.Kind.FACILITY_REPORT),
            ('施設報告ポスター', Session.Kind.FACILITY_REPORT),
            ('招待講演', Session.Kind.OTHER),
            ('', Session.Kind.OTHER),
        ):
            with self.subTest(value=value):
                self.assertEqual(Presentation(presentation_format=value).format_kind, expected)
                self.assertEqual(presentation_kind(value, '通常セッション'), expected)
                # The legacy name fallback must not override an explicit oral/poster format.
                fallback = Session.Kind.FACILITY_REPORT if expected == Session.Kind.OTHER else expected
                self.assertEqual(presentation_kind(value, 'ポスター①②'), fallback)

    def test_program_columns_match_duplicate_occurrences_and_missing_optional_columns(self):
        from .program_excel import program_column_positions

        headers = list(HEADERS)
        headers[2], headers[33] = headers[33], headers[2]
        headers[7] = f' {headers[7]} '
        headers[14] = None
        positions = program_column_positions(headers)
        self.assertEqual(positions[2], 33)
        self.assertEqual(positions[33], 2)
        self.assertEqual((positions[7], positions[36]), (7, 36))
        self.assertIsNone(positions[14])
        headers[36] = None
        self.assertIsNone(program_column_positions(headers)[36])
        headers[33] = None
        with self.assertRaisesMessage(ValueError, '演題登録番号'):
            program_column_positions(headers)


class OrganizerTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user('editor', password='secret', is_staff=True)
        self.user.user_permissions.add(*Permission.objects.filter(content_type__app_label='program'))
        self.client.force_login(self.user)
        self.meeting = AnnualMeeting.objects.create(name='年会', abbreviation='PASJ2026',
            start_date=date(2026, 9, 19), end_date=date(2026, 9, 21), location='東京', timetable_published=True)
        self.session = Session.objects.create(name='加速器', code='FRO', annual_meeting=self.meeting,
            start_time=time(10, 0), minutes_per_presentation=20)
        self.first = Presentation.objects.create(annual_meeting=self.meeting, submission_number='A1', title='第一演題')
        self.second = Presentation.objects.create(annual_meeting=self.meeting, submission_number='A2', title='第二演題')

    def move(self, presentation, session_id, order):
        return self.client.post(reverse('move_presentation'),
                                json.dumps({'presentation_id': presentation.pk, 'session_id': session_id,
                                            'meeting_id': self.meeting.pk, 'order': order}),
                                content_type='application/json')

    def test_presentations_are_scoped_to_meeting(self):
        other = AnnualMeeting.objects.create(name='翌年会', abbreviation='PASJ2027',
            start_date=date(2027, 9, 19), end_date=date(2027, 9, 21), location='大阪')
        self.assertNotContains(self.client.get(reverse('organize', args=[2027])), '第一演題')
        other_talk = Presentation.objects.create(annual_meeting=other, submission_number='A1', title='翌年の演題')
        self.assertContains(self.client.get(reverse('organize', args=[2027])), '翌年の演題')
        self.assertNotContains(self.client.get(reverse('organize', args=[2026])), '翌年の演題')
        self.assertEqual(self.move(other_talk, self.session.pk, [other_talk.pk]).status_code, 400)
        self.assertEqual(self.move(self.first, None, [self.first.pk, self.second.pk, other_talk.pk]).status_code, 409)

    def test_timetable_json_download(self):
        room = Venue.objects.create(annual_meeting=self.meeting, name='A会場')
        self.session.date = self.meeting.start_date
        self.session.venue = room
        self.session.save()
        self.move(self.first, self.session.pk, [self.first.pk])
        self.first.status = Presentation.Status.WITHDRAWN
        self.first.save(update_fields=['status'])
        Session.objects.create(annual_meeting=self.meeting, name='休憩',
            date=self.meeting.start_date, start_time=time(11), empty_duration_minutes=15)
        Session.objects.create(annual_meeting=self.meeting, name='未設定')
        Session.objects.create(annual_meeting=self.meeting, name='会期外',
            date=date(2026, 9, 22), start_time=time(10))
        poster = Session.objects.create(annual_meeting=self.meeting, name='ポスター',
            kind=Session.Kind.POSTER, date=self.meeting.start_date,
            start_time=time(13), slot_duration_minutes=90)
        Session.objects.create(annual_meeting=self.meeting, name='施設報告',
            kind=Session.Kind.FACILITY_REPORT, poster_session_one=poster,
            date=self.meeting.start_date, start_time=time(13))
        Session.objects.create(annual_meeting=self.meeting, name='口頭',
            kind=Session.Kind.ORAL, date=self.meeting.start_date,
            start_time=time(15), talk_limit=3, minutes_per_presentation=20)
        Session.objects.create(annual_meeting=self.meeting, name='空枠',
            date=self.meeting.start_date, start_time=time(17))
        other = AnnualMeeting.objects.create(name='翌年会', abbreviation='PASJ2027',
            start_date=date(2027, 9, 19), end_date=date(2027, 9, 21), location='大阪')
        url = reverse('export_timetable_json', args=[2026])
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response['Content-Disposition'],
                         'attachment; filename="pasj2026_timetable.json"')
        self.assertEqual(response['Content-Type'], 'application/json; charset=utf-8')
        rows = response.json()
        self.assertEqual(rows[0], {
            'date': '2026-09-19', 'start_time': '10:00', 'end_time': '10:20',
            'session': '加速器', 'session_code': 'FRO', 'kind': 'other', 'room': 'A会場',
        })
        self.assertEqual([row['session'] for row in rows], ['加速器', '休憩', 'ポスター', '口頭', '空枠'])
        self.assertEqual([row['end_time'] for row in rows], ['10:20', '11:15', '14:30', '16:00', '17:30'])
        self.assertIsNone(rows[1]['room'])
        self.assertNotContains(response, '第一演題')
        days, _ = build_timetable(self.meeting)
        self.assertEqual(len(rows), sum(len(day['sessions']) for day in days))
        self.assertEqual(self.client.get(reverse('export_timetable_json', args=[other.year])).json(), [])
        self.assertEqual(self.client.get(reverse('export_timetable_json', args=[2028])).status_code, 404)
        self.assertEqual(self.client.post(url).status_code, 405)
        self.assertContains(self.client.get(reverse('organize', args=[2026])), url)
        self.assertContains(self.client.get(reverse('organize', args=[2026]) + '?tab=timetable'), url)

    def test_timetable_json_download_requires_board_permissions(self):
        url = reverse('export_timetable_json', args=[2026])
        self.client.logout()
        self.assertEqual(self.client.get(url).status_code, 302)
        reader = get_user_model().objects.create_user('timetable-json-reader')
        self.client.force_login(reader)
        self.assertEqual(self.client.get(url).status_code, 403)
        reader.user_permissions.add(Permission.objects.get(content_type__app_label='program', codename='view_presentation'))
        self.assertEqual(self.client.get(url).status_code, 403)
        reader.user_permissions.add(Permission.objects.get(content_type__app_label='program', codename='view_session'))
        self.assertEqual(self.client.get(url).status_code, 200)

    def test_program_json_download(self):
        self.session.date = self.meeting.start_date
        self.session.save()
        self.move(self.first, self.session.pk, [self.first.pk])
        self.first.authors.create(position=1, is_presenter=True, family_name='山田', given_name='太郎')
        self.first.status = Presentation.Status.WITHDRAWN
        self.first.save(update_fields=['status'])
        with patch('program.program_excel.Workbook', side_effect=AssertionError('JSON must not create XLSX')):
            response = self.client.get(reverse('export_program_json', args=[2026]))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response['Content-Disposition'], 'attachment; filename="pasj2026_program.json"')
        self.assertEqual(response['Content-Type'], 'application/json; charset=utf-8')
        rows = response.json()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['submission_id'], 'A1')
        self.assertEqual(rows[0]['talk_id'], 'FRO01')
        self.assertEqual(rows[0]['title_ja'], '第一演題')
        self.assertEqual(rows[0]['date'], '9月19日')
        self.assertEqual(rows[0]['coauthors'][0]['last_name'], '山田')
        self.assertEqual(rows[0]['coauthors'][0]['index'], 1)
        self.assertNotIn('メールアドレス', rows[0])
        self.assertContains(self.client.get(reverse('organize', args=[2026])),
                            reverse('export_program_json', args=[2026]))
        other = AnnualMeeting.objects.create(name='翌年会', abbreviation='PASJ2027',
            start_date=date(2027, 9, 19), end_date=date(2027, 9, 21), location='大阪')
        self.assertEqual(self.client.get(reverse('export_program_json', args=[other.year])).json(), [])
        self.assertEqual(self.client.get(reverse('export_program_json', args=[2028])).status_code, 404)

    def test_program_json_download_requires_board_permissions(self):
        url = reverse('export_program_json', args=[2026])
        self.client.logout()
        self.assertEqual(self.client.get(url).status_code, 302)
        reader = get_user_model().objects.create_user('json-reader')
        self.client.force_login(reader)
        self.assertEqual(self.client.get(url).status_code, 403)
        reader.user_permissions.add(Permission.objects.get(content_type__app_label='program', codename='view_presentation'))
        self.assertEqual(self.client.get(url).status_code, 403)
        reader.user_permissions.add(Permission.objects.get(content_type__app_label='program', codename='view_session'))
        self.assertEqual(self.client.get(url).status_code, 200)

    def test_program_pdf_html(self):
        from .program_pdf import build_program_html, ProgramPDFError
        with self.assertRaises(ProgramPDFError):
            build_program_html(self.meeting)
        self.session.date = self.meeting.start_date
        self.session.save()
        self.move(self.first, self.session.pk, [self.first.pk])
        self.first.refresh_from_db()
        self.first.title = '電子<sup>2</sup><img src="https://example.com/x">'
        self.first.confirmed_category = 'ビーム'
        self.first.status = Presentation.Status.WITHDRAWN
        self.first.save()
        self.first.authors.create(position=1, is_presenter=True, family_name='山田',
                                  given_name='太郎', family_name_en='Yamada', affiliation_en='KEK')
        SessionChair.objects.create(session=self.session, category='ビーム', name='座長氏名')
        document = build_program_html(self.meeting)
        for expected in ('電子<sup>2</sup>', '&lt;img', 'FRO01', '取り消し',
                         'withdrawn', 'ビーム', '座長氏名', '山田 太郎', 'KEK', '9月19日（土）'):
            self.assertIn(expected, document)
        self.assertNotIn('<img', document)
        self.assertNotIn(self.second.title, document)
        other = AnnualMeeting.objects.create(name='翌年', abbreviation='PASJ2027',
            start_date=date(2027, 9, 19), end_date=date(2027, 9, 21))
        with self.assertRaises(ProgramPDFError):
            build_program_html(other)

    def test_program_pdf_download_and_permissions(self):
        from .program_pdf import ProgramPDFError
        url = reverse('export_program_pdf', args=[2026])
        with patch('program.views.build_program_pdf', return_value=b'%PDF-1.7\n') as build:
            response = self.client.get(url)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response['Content-Type'], 'application/pdf')
            self.assertEqual(response['Content-Disposition'], 'attachment; filename="pasj2026_program.pdf"')
            build.assert_called_once_with(self.meeting)
            self.assertEqual(self.client.post(url).status_code, 405)
            self.assertEqual(self.client.get(reverse('export_program_pdf', args=[2030])).status_code, 404)
            self.client.logout()
            self.assertEqual(self.client.get(url).status_code, 302)
            reader = get_user_model().objects.create_user('pdf-reader')
            self.client.force_login(reader)
            self.assertEqual(self.client.get(url).status_code, 403)
            reader.user_permissions.add(Permission.objects.get(content_type__app_label='program', codename='view_presentation'))
            self.assertEqual(self.client.get(url).status_code, 403)
            reader.user_permissions.add(Permission.objects.get(content_type__app_label='program', codename='view_session'))
            self.assertEqual(self.client.get(url).status_code, 200)
        with patch('program.views.build_program_pdf', side_effect=ProgramPDFError('PDF生成エラー')):
            response = self.client.get(url, follow=True)
            self.assertContains(response, 'PDF生成エラー')

    def test_program_pdf_process_and_cleanup(self):
        import subprocess
        from pathlib import Path
        from .program_pdf import export_program_pdf, ProgramPDFError
        self.move(self.first, self.session.pk, [self.first.pk])
        directories = []

        def render(command, **kwargs):
            directory = kwargs['cwd']
            directories.append(directory)
            self.assertTrue((directory / 'program.html').exists())
            self.assertTrue((directory / 'program.css').exists())
            self.assertEqual(command[0], '/usr/local/bin/vivliostyle')
            (directory / 'program.pdf').write_bytes(b'%PDF-1.7\n')

        with self.settings(VIVLIOSTYLE_CLI='/usr/local/bin/vivliostyle', PROGRAM_PDF_TIMEOUT=10):
            with patch('program.program_pdf.subprocess.run', side_effect=render):
                self.assertEqual(export_program_pdf(self.meeting), b'%PDF-1.7\n')
                self.assertEqual(export_program_pdf(self.meeting), b'%PDF-1.7\n')
        self.assertNotEqual(directories[0], directories[1])
        self.assertTrue(all(not Path(directory).exists() for directory in directories))
        for error in (FileNotFoundError(), subprocess.CalledProcessError(1, 'vivliostyle'),
                      subprocess.TimeoutExpired('vivliostyle', 10)):
            with self.subTest(error=error), patch('program.program_pdf.subprocess.run', side_effect=error):
                with self.assertRaises(ProgramPDFError):
                    export_program_pdf(self.meeting)

    def test_abstract_import_can_reuse_submission_number_in_another_meeting(self):
        other = AnnualMeeting.objects.create(name='翌年会', abbreviation='PASJ2027',
            start_date=date(2027, 9, 19), end_date=date(2027, 9, 21), location='大阪')
        book = Workbook()
        sheet = book.active
        sheet.append(['演題登録番号', '題目', '発表形式', '年会賞への応募応募', '連名者[1]区分'])
        sheet.append(['A1', '翌年の演題', '口頭発表', 'エントリーしない [Not entry]', ''])
        output = BytesIO()
        book.save(output)
        output.seek(0)
        output.name = 'abstract.xlsx'
        response = self.client.post(reverse('import_abstract_excel', args=[other.year]), {'file': output})
        self.assertEqual(response.status_code, 302)
        self.assertEqual(Presentation.objects.get(annual_meeting=other, submission_number='A1').title, '翌年の演題')
        self.first.refresh_from_db()
        self.assertEqual(self.first.title, '第一演題')

    def test_public_timetable_is_read_only_and_editor_has_tabs(self):
        self.session.date = date(2026, 9, 19)
        self.session.save(update_fields=['date'])
        public = self.client.get(reverse('timetable', args=[2026]))
        self.assertEqual(public.status_code, 200)
        self.assertFalse(public.context['can_move_sessions'])
        self.assertNotContains(public, 'class="session-block draggable-session"')
        self.assertNotContains(public, 'timetable-csrf')
        self.assertNotContains(public, reverse('move_session_time', args=[2026]))
        self.assertNotContains(public, 'aria-label="編成画面"')
        self.assertEqual(self.client.get(reverse('timetable_legacy', args=[2026])).status_code, 200)
        board = self.client.get(reverse('organize', args=[2026]))
        self.assertContains(board, 'aria-current="page">セッション編成</a>')
        editor = self.client.get(reverse('organize', args=[2026]) + '?tab=timetable')
        self.assertEqual(editor.status_code, 200)
        self.assertTrue(editor.context['can_move_sessions'])
        self.assertContains(editor, 'aria-current="page">タイムテーブル</a>')
        self.assertContains(editor, 'draggable-session')
        self.assertContains(editor, reverse('move_session_time', args=[2026]))
        self.client.logout()
        self.assertEqual(self.client.get(reverse('timetable', args=[2026])).status_code, 200)
        denied = self.client.get(reverse('organize', args=[2026]) + '?tab=timetable')
        self.assertRedirects(denied, '/login/?next=/organize/2026/%3Ftab%3Dtimetable')
        move_denied = self.client.post(reverse('move_session_time', args=[2026]),
            json.dumps({'session_id': self.session.pk}), content_type='application/json')
        self.assertEqual(move_denied.status_code, 302)
        self.assertTrue(move_denied['Location'].startswith('/login/?next='))
        self.assertRedirects(self.client.post(reverse('login'), {
            'username': 'editor', 'password': 'secret', 'next': reverse('organize', args=[2026]),
        }), reverse('organize', args=[2026]))

    def test_nonstaff_account_with_permissions_can_edit(self):
        editor = get_user_model().objects.create_user('organizer', password='secret')
        editor.user_permissions.add(*Permission.objects.filter(
            content_type__app_label='program', codename__in=('view_session', 'view_presentation', 'change_session')))
        self.client.force_login(editor)
        self.assertEqual(self.client.get(reverse('organize', args=[2026])).status_code, 200)
        self.assertTrue(self.client.get(reverse('organize', args=[2026]) + '?tab=timetable').context['can_move_sessions'])

    def test_program_excel_edits_update_existing_presentation_and_authors(self):
        from .models import Author
        from .program_data import author_column

        self.session.date = self.meeting.start_date
        self.session.venue = Venue.objects.create(annual_meeting=self.meeting, name='会場')
        self.session.save()
        self.first.session = self.session
        self.first.session_order = 1
        self.first.presentation_format = '口頭発表 [Oral]'
        self.first.organizer_note = '保持するメモ'
        self.first.status = Presentation.Status.WITHDRAWN
        self.first.save()
        Author.objects.create(presentation=self.first, position=1, is_presenter=True,
                              family_name='山田', given_name='太郎', affiliation='旧所属')
        Author.objects.create(presentation=self.first, position=2, family_name='旧共著者')

        def edited_file(changes, omit=()):
            book = load_workbook(BytesIO(export_program(self.meeting)))
            for column, value in changes.items():
                book.active.cell(2, column, value)
            for column in sorted(omit, reverse=True):
                book.active.delete_cols(column)
            output = BytesIO()
            book.save(output)
            output.seek(0)
            return output

        import_program(edited_file({16: '鈴木', 23: '新所属', 34: '修正題目',
                                   35: 'New title', 36: '修正要旨', 15: 'new@example.com',
                                   48: '元表記も修正', 38: '第2希望',
                                   author_column(2) + 1: '新共著者'}), self.meeting)
        self.first.refresh_from_db()
        self.assertEqual(self.first.title, '修正題目')
        self.assertEqual(self.first.title_en, 'New title')
        self.assertEqual(self.first.abstract, '修正要旨')
        self.assertEqual(self.first.email, 'new@example.com')
        self.assertEqual(self.first.author_text, '元表記も修正')
        self.assertEqual(self.first.category_second, '第2希望')
        self.assertEqual(self.first.organizer_note, '保持するメモ')
        self.assertEqual(self.first.status, Presentation.Status.WITHDRAWN)
        presenter = self.first.authors.get(position=1)
        self.assertEqual((presenter.family_name, presenter.affiliation), ('鈴木', '新所属'))
        self.assertEqual(self.first.authors.get(position=2).family_name, '新共著者')
        import_program(edited_file({author_column(1) + 2: '次郎'}), self.meeting)
        self.assertEqual(self.first.authors.get(position=1).given_name, '次郎')
        # Conflicting duplicated fields reject the entire file, including title edits.
        with self.assertRaisesMessage(ValueError, '矛盾'):
            import_program(edited_file({16: '佐藤', author_column(1) + 1: '田中',
                                        34: '取り込まない題目'}), self.meeting)
        self.first.refresh_from_db()
        self.assertEqual(self.first.title, '修正題目')
        self.assertEqual(self.first.authors.get(position=1).family_name, '鈴木')
        # Missing optional columns preserve database values; empty cells clear them.
        import_program(edited_file({35: ''}, omit=(15,)), self.meeting)
        self.first.refresh_from_db()
        self.assertEqual(self.first.email, 'new@example.com')
        self.assertEqual(self.first.title_en, '')
        rows = list(load_workbook(BytesIO(export_program(self.meeting))).active.values)
        self.assertEqual(rows[1][15:17], ('鈴木', '次郎'))
        # A presenter change uses the coauthor marker; unchanged summary fields
        # must not overwrite the newly selected presenter's name.
        import_program(edited_file({author_column(1): '連名者',
                                    author_column(2): '登壇者'}), self.meeting)
        self.assertEqual(self.first.authors.get(is_presenter=True).family_name, '新共著者')
        import_program(edited_file({author_column(1) + 1: '',
                                    author_column(1) + 2: ''}), self.meeting)
        self.assertFalse(self.first.authors.filter(position=1).exists())

    def test_program_excel_import_and_export_roundtrip(self):
        book = Workbook()
        sheet = book.active
        sheet.append(HEADERS)
        def add(number, session_name, format_name, category, program_number, day, slot, room, chair='', award=False):
            row = [None] * len(HEADERS)
            for column, value in {3: number, 5: format_name, 6: session_name, 7: category,
                                  9: program_number, 10: day, 11: slot, 12: room,
                                  13: chair, 34: f'{number}の題目', 37: category,
                                  39: 'エントリーする [Entry]' if award else 'エントリーしない [Not entry]'}.items():
                row[column - 1] = value
            sheet.append(row)
        add('A1', '口頭発表①', '口頭発表 [Oral]', '加速器', 'FRO01', date(2026, 9, 19),
            '10:00-10:40', 'A会場', '山田', award=True)
        add('A2', '口頭発表①', '口頭発表 [Oral]', 'ビーム', 'FRO02', date(2026, 9, 19),
            '10:00-10:40', 'A会場', '佐藤')
        add('P1', 'ポスターセッション①', 'ポスター発表 [Poster]', '加速器', 'P001',
            date(2026, 9, 19), '12:00-13:00', '展示室')
        add('P2', 'ポスターセッション②', 'ポスター発表 [Poster]', '加速器', 'P002',
            date(2026, 9, 20), '12:00-13:00', '展示室')
        add('F1', 'ポスターセッション①②', '施設技術報告ポスター [Status report]', '加速器',
            'FP001', '9月19日・20日', '12:00-13:00/12:00-13:00', '展示室')
        output = BytesIO()
        book.save(output)
        output.seek(0)
        output.name = 'program.xlsx'
        response = self.client.post(reverse('import_program_excel', args=[self.meeting.year]), {'file': output})
        self.assertEqual(response.status_code, 302)
        self.assertEqual(Presentation.objects.filter(session__annual_meeting=self.meeting).count(), 5)
        self.assertTrue(Presentation.objects.get(annual_meeting=self.meeting,
                                                 submission_number='A1').applies_for_annual_award)
        self.assertEqual(Session.objects.filter(annual_meeting=self.meeting, kind=Session.Kind.ORAL).count(), 1)
        oral = Session.objects.get(annual_meeting=self.meeting, kind=Session.Kind.ORAL)
        self.assertEqual(dict(oral.chairs.values_list('category', 'name')), {'加速器': '山田', 'ビーム': '佐藤'})
        report = Session.objects.get(annual_meeting=self.meeting, kind=Session.Kind.FACILITY_REPORT)
        self.assertNotEqual(report.poster_session_one_id, report.poster_session_two_id)
        exported = self.client.get(reverse('export_program_excel', args=[self.meeting.year]))
        self.assertEqual(exported.status_code, 200)
        self.assertIn('filename="pasj2026_program.xlsx"', exported['Content-Disposition'])
        rows = list(load_workbook(BytesIO(exported.content), read_only=True, data_only=True).active.values)
        self.assertEqual(len(rows[0]), len(HEADERS))
        self.assertEqual(len(rows), 6)
        self.assertEqual(rows[1][38], 'エントリーする [Entry]')
        self.assertEqual(len(read_program(BytesIO(exported.content), self.meeting)), 4)
        from .program_json import convert_row
        json_export = self.client.get(reverse('export_program_json', args=[self.meeting.year]))
        expected = []
        for values in rows[1:]:
            record = {}
            for header, value in zip(rows[0], values):
                record.setdefault(header, value)
            expected.append(convert_row(record))
        self.assertEqual(json_export.json(), expected)
        facility = next(record for record in json_export.json() if record['submission_id'] == 'F1')
        self.assertEqual(facility['date'], '9月19日・9月20日')
        self.assertEqual(facility['time'], '12:00-13:00/12:00-13:00')
        from .program_pdf import build_program_html
        pdf_html = build_program_html(self.meeting)
        self.assertIn('9月19日（土）・9月20日（日）', pdf_html)
        self.assertIn('12:00-13:00/12:00-13:00', pdf_html)
        reordered = Workbook()
        order = list(range(len(HEADERS)))
        order[2], order[33] = order[33], order[2]
        for row in rows:
            reordered.active.append([row[index] for index in order])
        reordered_bytes = BytesIO()
        reordered.save(reordered_bytes)
        reordered_bytes.seek(0)
        self.assertEqual(len(read_program(reordered_bytes, self.meeting)), 4)

    def test_abstract_import_button_in_unassigned_panel(self):
        board = self.client.get(reverse('organize', args=[self.meeting.year]))
        self.assertContains(board, 'data-open-dialog="abstract-import-dialog"')
        self.assertContains(board, 'aria-label="abstract.xlsx をインポート"')
        book = Workbook()
        sheet = book.active
        sheet.append(['演題登録番号', '題目', '発表形式', '年会賞への応募応募',
                      '連名者[1]区分', '連名者[1]姓', '連名者[1]名'])
        sheet.append(['A3', '追加演題', '口頭発表 [Oral]', 'エントリーする [Entry]',
                      '登壇者', '山田', '太郎'])
        output = BytesIO()
        book.save(output)
        output.seek(0)
        output.name = 'abstract.xlsx'
        response = self.client.post(reverse('import_abstract_excel', args=[self.meeting.year]), {'file': output})
        self.assertEqual(response.status_code, 302)
        imported = Presentation.objects.get(submission_number='A3')
        self.assertIsNone(imported.session_id)
        self.assertTrue(imported.applies_for_annual_award)
        board = self.client.get(reverse('organize', args=[self.meeting.year]))
        self.assertContains(board, '追加演題')
        self.assertContains(board, '年会賞応募')

    def test_program_import_rejects_wrong_meeting_date_without_changes(self):
        book = Workbook()
        sheet = book.active
        sheet.append(HEADERS)
        row = [None] * len(HEADERS)
        for column, value in {3: 'A1', 5: '口頭発表 [Oral]', 6: '口頭発表①',
                              10: date(2025, 8, 26), 11: '10:00-10:20',
                              12: 'A会場', 34: '第一演題'}.items():
            row[column - 1] = value
        sheet.append(row)
        output = BytesIO()
        book.save(output)
        output.seek(0)
        output.name = 'program.xlsx'
        response = self.client.post(reverse('import_program_excel', args=[self.meeting.year]), {'file': output})
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, '会期外です')
        self.assertEqual(Session.objects.count(), 1)
        self.assertIsNone(Presentation.objects.get(pk=self.first.pk).session_id)

    def test_board_actions_use_icons_and_create_dialog_keeps_errors(self):
        board = self.client.get(reverse('organize', args=[self.meeting.year]))
        self.assertContains(board, 'data-open-dialog="session-create-dialog"')
        self.assertContains(board, 'data-open-dialog="program-import-dialog"')
        self.assertContains(board, 'data-open-dialog="abstract-import-dialog"')
        self.assertContains(board, 'aria-label="プログラムをエクスポート"')
        self.assertContains(board, '<dialog id="session-create-dialog"')
        self.assertNotContains(board, '<details class="create"')
        invalid = self.client.post(reverse('create_session', args=[self.meeting.year]), {
            'name': '定員なし', 'kind': Session.Kind.ORAL,
            'date': '2026-09-19', 'start_time': '11:00',
        })
        self.assertEqual(invalid.status_code, 200)
        self.assertContains(invalid, 'data-open-on-error="true"')
        self.assertContains(invalid, '講演数を1件以上指定してください。')

    def test_confirmed_category_defaults_on_assignment_and_can_be_changed(self):
        self.first.category_first = '加速器技術'
        self.first.category_second = 'ビーム物理'
        self.first.save(update_fields=['category_first', 'category_second'])
        moved = self.move(self.first, self.session.pk, [self.first.pk])
        self.assertEqual(moved.status_code, 200)
        self.assertEqual(moved.json()['confirmed_category'], '加速器技術')
        self.first.refresh_from_db()
        self.assertEqual(self.first.confirmed_category, '加速器技術')
        board = self.client.get(reverse('organize', args=[2026]))
        self.assertContains(board, '<span class="program-number">FRO01</span><span class="assigned-category"><span class="category-value">加速器技術</span></span>', html=True)
        url = reverse('edit_presentation', args=[self.first.pk])
        response = self.client.post(url, {
            'title': self.first.title, 'category_first': '加速器技術',
            'category_second': 'ビーム物理', 'confirmed_category': 'ビーム物理',
            'status': Presentation.Status.ACTIVE,
        })
        self.assertEqual(response.status_code, 200)
        self.first.refresh_from_db()
        self.assertEqual(self.first.confirmed_category, 'ビーム物理')
        self.assertContains(self.client.get(reverse('organize', args=[2026])), '<span class="category-value">ビーム物理</span>', html=True)
        self.assertEqual(self.move(self.first, self.session.pk, [self.first.pk]).status_code, 200)
        self.first.refresh_from_db()
        self.assertEqual(self.first.confirmed_category, 'ビーム物理')
        self.assertEqual(self.move(self.first, None, [self.second.pk, self.first.pk]).status_code, 200)
        self.first.refresh_from_db()
        self.assertEqual(self.first.confirmed_category, '')

    def test_session_popup_edits_and_renumbers_withdrawn_talk(self):
        self.move(self.first, self.session.pk, [self.first.pk])
        self.first.refresh_from_db()
        self.first.status = Presentation.Status.WITHDRAWN
        self.first.save()
        url = reverse('edit_session', args=[self.session.pk])
        self.assertContains(self.client.get(url), 'session-edit-form')
        response = self.client.post(url, {
            'session-name': '変更後', 'session-code': 'NEW', 'session-kind': 'other',
            'session-start_time': '14:00', 'session-minutes_per_presentation': '20',
            'session-annual_meeting': '999999',
        })
        self.assertEqual(response.status_code, 200)
        self.session.refresh_from_db()
        self.first.refresh_from_db()
        self.assertEqual(self.session.name, '変更後')
        self.assertEqual(self.session.end_time, time(14, 20))
        self.assertEqual(self.session.annual_meeting, self.meeting)
        self.assertEqual(self.first.program_number, 'NEW01')
        self.assertEqual(self.first.status, Presentation.Status.WITHDRAWN)

    def test_session_popup_rejects_invalid_date_and_number_conflict(self):
        self.move(self.first, self.session.pk, [self.first.pk])
        self.second.program_number = 'NEW01'
        self.second.save()
        url = reverse('edit_session', args=[self.session.pk])
        data = {'session-name': '変更後', 'session-code': 'NEW', 'session-kind': 'other',
                'session-start_time': '10:00', 'session-minutes_per_presentation': '20'}
        response = self.client.post(url, data)
        self.assertContains(response, '重複', status_code=400)
        self.session.refresh_from_db()
        self.assertEqual(self.session.code, 'FRO')
        self.assertEqual(self.session.name, '加速器')
        data.update({'session-code': 'FRO', 'session-date': '2027-01-01'})
        self.assertEqual(self.client.post(url, data).status_code, 400)
        self.session.refresh_from_db()
        self.assertEqual(self.session.name, '加速器')

    def test_session_popup_requires_change_permission(self):
        self.user.user_permissions.remove(Permission.objects.get(codename='change_session', content_type__app_label='program'))
        url = reverse('edit_session', args=[self.session.pk])
        self.assertEqual(self.client.get(url).status_code, 403)
        self.assertEqual(self.client.post(url, {}).status_code, 403)
        board = self.client.get(reverse('organize', args=[2026]))
        self.assertNotContains(board, 'class="edit-session ')
        self.client.logout()
        self.assertEqual(self.client.get(url).status_code, 302)

    def test_session_popup_saves_chairs_and_session_together(self):
        self.session.kind = Session.Kind.ORAL
        self.session.talk_limit = 2
        self.session.date = self.meeting.start_date
        self.session.save()
        SessionChair.objects.create(session=self.session, category='ビーム', name='旧座長')
        url = reverse('edit_session', args=[self.session.pk])
        self.assertContains(self.client.get(url), 'name="chairs-chair_0"')
        data = {'session-name': '更新した口頭セッション', 'session-code': 'NEW',
                'session-kind': 'oral', 'session-date': '2026-09-19',
                'session-start_time': '10:00', 'session-minutes_per_presentation': '20',
                'session-talk_limit': '2', 'chairs-chair_0': '新座長'}
        invalid = dict(data, **{'chairs-chair_0': '長' * 201})
        self.assertEqual(self.client.post(url, invalid).status_code, 400)
        self.session.refresh_from_db()
        self.assertEqual(self.session.name, '加速器')
        self.assertEqual(self.session.chairs.get().name, '旧座長')
        invalid = dict(data, **{'session-talk_limit': '0'})
        self.assertContains(self.client.post(url, invalid), '新座長', status_code=400)
        self.assertEqual(self.session.chairs.get().name, '旧座長')
        self.assertEqual(self.client.post(url, data).status_code, 200)
        self.session.refresh_from_db()
        self.assertEqual(self.session.name, '更新した口頭セッション')
        self.assertEqual(self.session.chairs.get().name, '新座長')
        data['chairs-chair_0'] = ''
        self.assertEqual(self.client.post(url, data).status_code, 200)
        self.assertFalse(self.session.chairs.exists())

    def test_oral_session_has_chair_for_each_confirmed_category(self):
        oral = Session.objects.create(name='口頭', kind=Session.Kind.ORAL, talk_limit=2,
            annual_meeting=self.meeting, date=date(2026, 9, 19), start_time=time(11, 0))
        for talk, category in ((self.first, '加速器技術'), (self.second, 'ビーム物理')):
            talk.presentation_format = '口頭発表'
            talk.category_first = category
            talk.save(update_fields=['presentation_format', 'category_first'])
        self.assertEqual(self.move(self.first, oral.pk, [self.first.pk]).status_code, 200)
        self.assertEqual(self.move(self.second, oral.pk, [self.first.pk, self.second.pk]).status_code, 200)
        url = reverse('edit_session_chairs', args=[oral.pk])
        self.assertContains(self.client.get(url), '加速器技術')
        self.assertEqual(self.client.post(url, {'chair_0': '山田', 'chair_1': '佐藤'}).status_code, 200)
        self.assertEqual(dict(oral.chairs.values_list('category', 'name')),
                         {'ビーム物理': '山田', '加速器技術': '佐藤'})
        self.assertNotContains(self.client.get(reverse('organize', args=[2026])), 'class="edit-chairs')
        self.assertContains(self.client.get(reverse('timetable', args=[2026])), '座長（ビーム物理）: 山田')
        self.assertEqual(self.client.get(reverse('edit_session_chairs', args=[self.session.pk])).status_code, 404)

    def test_move_and_reorder_and_unassign(self):
        self.assertEqual(self.move(self.first, self.session.pk, [self.first.pk]).status_code, 200)
        self.session.refresh_from_db()
        self.assertEqual(self.session.end_time, time(10, 20))
        self.first.refresh_from_db()
        self.assertEqual(self.first.program_number, 'FRO01')
        self.assertEqual(self.move(self.second, self.session.pk, [self.second.pk, self.first.pk]).status_code, 200)
        self.session.refresh_from_db()
        self.assertEqual(self.session.end_time, time(10, 40))
        self.first.refresh_from_db()
        self.second.refresh_from_db()
        self.assertEqual((self.second.session_order, self.first.session_order), (1, 2))
        self.assertEqual((self.second.program_number, self.first.program_number), ('FRO01', 'FRO02'))
        self.assertEqual(self.move(self.first, None, [self.first.pk]).status_code, 200)
        self.first.refresh_from_db()
        self.assertIsNone(self.first.session_id)
        self.assertIsNone(self.first.program_number)
        self.session.refresh_from_db()
        self.assertEqual(self.session.end_time, time(10, 20))
        self.second.refresh_from_db()
        self.assertEqual(self.second.program_number, 'FRO01')

    def test_withdrawal_preserves_program_numbers(self):
        self.move(self.first, self.session.pk, [self.first.pk])
        self.move(self.second, self.session.pk, [self.first.pk, self.second.pk])
        response = self.move(self.second, self.session.pk, [self.second.pk, self.first.pk])
        self.assertEqual(response.status_code, 200)
        self.first.refresh_from_db()
        self.second.refresh_from_db()
        self.assertEqual((self.second.program_number, self.first.program_number), ('FRO01', 'FRO02'))
        self.second.status = Presentation.Status.WITHDRAWN
        self.second.save(update_fields=['status'])
        self.first.refresh_from_db()
        self.second.refresh_from_db()
        self.assertEqual(self.first.program_number, 'FRO02')
        self.assertEqual(self.second.program_number, 'FRO01')
        self.session.refresh_from_db()
        self.assertEqual(self.session.end_time, time(10, 40))
        third = Presentation.objects.create(annual_meeting=self.meeting, submission_number='A3', title='第三演題')
        self.assertEqual(self.move(third, self.session.pk,
                                   [self.second.pk, self.first.pk, third.pk]).status_code, 200)
        self.second.refresh_from_db()
        self.assertEqual(self.second.program_number, 'FRO01')
        self.session.refresh_from_db()
        self.assertEqual(self.session.end_time, time(11, 0))

    def test_admin_status_actions_preserve_assignment_numbers_and_duration(self):
        from django.contrib import admin
        from .admin import PresentationAdmin

        self.move(self.first, self.session.pk, [self.first.pk])
        self.move(self.second, self.session.pk, [self.first.pk, self.second.pk])
        model_admin = PresentationAdmin(Presentation, admin.site)
        for action, old_status, new_status in (
            (model_admin.withdraw, Presentation.Status.ACTIVE, Presentation.Status.WITHDRAWN),
            (model_admin.restore, Presentation.Status.WITHDRAWN, Presentation.Status.ACTIVE),
        ):
            with self.subTest(status=new_status):
                # The queryset stops matching after the update; session IDs must be read first.
                action(None, Presentation.objects.filter(pk=self.first.pk, status=old_status))
                self.first.refresh_from_db()
                self.second.refresh_from_db()
                self.session.refresh_from_db()
                self.assertEqual(self.first.status, new_status)
                self.assertEqual(self.first.session_id, self.session.pk)
                self.assertEqual((self.first.program_number, self.second.program_number), ('FRO01', 'FRO02'))
                self.assertEqual(self.session.end_time, time(10, 40))

    def test_session_code_change_renumbers(self):
        self.move(self.first, self.session.pk, [self.first.pk])
        self.session.code = 'XYZ'
        self.session.save(update_fields=['code'])
        self.first.refresh_from_db()
        self.assertEqual(self.first.program_number, 'XYZ01')
        self.session.code = None
        self.session.save(update_fields=['code'])
        self.first.refresh_from_db()
        self.assertIsNone(self.first.program_number)

    def test_deleting_presentation_renumbers_session(self):
        self.move(self.first, self.session.pk, [self.first.pk])
        self.move(self.second, self.session.pk, [self.first.pk, self.second.pk])
        self.first.delete()
        self.second.refresh_from_db()
        self.session.refresh_from_db()
        self.assertEqual(self.second.program_number, 'FRO01')
        self.assertEqual(self.session.end_time, time(10, 20))

    def test_timetable_groups_by_day_and_venue_and_shows_talks(self):
        venue = Venue.objects.create(name='A会場', annual_meeting=self.meeting)
        self.session.date = date(2026, 9, 19)
        self.session.venue = venue
        self.session.save(update_fields=['date', 'venue'])
        self.move(self.first, self.session.pk, [self.first.pk])
        self.move(self.second, self.session.pk, [self.first.pk, self.second.pk])
        response = self.client.get(reverse('timetable', args=[2026]))
        self.assertContains(response, 'A会場')
        self.assertContains(response, 'FRO01–FRO02')
        self.assertContains(response, '10:00–10:20')
        self.assertContains(response, '10:20–10:40')
        self.assertContains(response, '第一演題')
        self.assertContains(response, '第二演題')
        self.assertContains(response, f'#session-{self.session.pk}')
        self.assertContains(response, 'class="day" data-date=', count=3)
        self.assertContains(response, 'data-date="2026-09-20"')
        self.assertNotContains(response, 'role="tab"')
        self.assertContains(self.client.get(reverse('timetable_index')), '/2026/')

    def test_withdrawn_talk_keeps_its_timetable_slot(self):
        self.move(self.first, self.session.pk, [self.first.pk])
        self.first.refresh_from_db()
        self.first.status = Presentation.Status.WITHDRAWN
        self.first.save(update_fields=['status'])
        board = self.client.get(reverse('organize', args=[2026]))
        self.assertContains(board, 'class="card withdrawn"')
        self.assertContains(board, 'data-status="withdrawn"')
        self.assertContains(board, '第一演題')
        self.session.date = date(2026, 9, 19)
        self.session.save(update_fields=['date'])
        response = self.client.get(reverse('timetable', args=[2026]))
        self.assertContains(response, 'class="withdrawn-row"')
        self.assertContains(response, '10:00–10:20')
        self.assertContains(response, '第一演題')
        self.assertContains(response, 'FRO01')
        self.session.refresh_from_db()
        self.assertEqual(self.session.end_time, time(10, 20))
        moved = self.client.post(reverse('move_session_time', args=[2026]),
            json.dumps({'session_id': self.session.pk, 'start_time': '11:00',
                        'expected_start': '10:00', 'expected_duration': 20}),
            content_type='application/json')
        self.assertEqual(moved.status_code, 200)
        self.assertEqual(moved.json()['end_time'], '11:20')

    def test_empty_session_duration_supports_breaks(self):
        break_session = Session.objects.create(
            name='昼休憩', annual_meeting=self.meeting, date=date(2026, 9, 19),
            start_time=time(12, 0), empty_duration_minutes=60,
        )
        self.assertEqual(break_session.end_time, time(13, 0))
        response = self.client.get(reverse('timetable', args=[2026]))
        self.assertContains(response, '昼休憩')
        self.assertContains(response, '12:00–13:00')

    def test_dragging_session_time_preserves_duration_and_shifts_talk_times(self):
        self.session.date = date(2026, 9, 19)
        self.session.save(update_fields=['date'])
        self.move(self.first, self.session.pk, [self.first.pk])
        self.move(self.second, self.session.pk, [self.first.pk, self.second.pk])
        self.first.refresh_from_db()
        self.first.start_time = time(10, 0)
        self.first.end_time = time(10, 20)
        self.first.save(update_fields=['start_time', 'end_time'])
        response = self.client.post(reverse('move_session_time', args=[2026]),
            json.dumps({'session_id': self.session.pk, 'start_time': '11:15',
                        'expected_start': '10:00', 'expected_duration': 40}),
            content_type='application/json')
        self.assertEqual(response.status_code, 200)
        self.session.refresh_from_db()
        self.first.refresh_from_db()
        self.assertEqual((self.session.start_time, self.session.end_time), (time(11, 15), time(11, 55)))
        self.assertEqual((self.first.start_time, self.first.end_time), (time(11, 15), time(11, 35)))

    def test_dragging_session_time_rejects_stale_and_unauthorized_changes(self):
        self.session.date = date(2026, 9, 19)
        self.session.save(update_fields=['date'])
        payload = {'session_id': self.session.pk, 'start_time': '11:00',
                   'expected_start': '09:00', 'expected_duration': 30}
        url = reverse('move_session_time', args=[2026])
        self.assertEqual(self.client.post(url, json.dumps(payload), content_type='application/json').status_code, 409)
        self.user.user_permissions.remove(Permission.objects.get(codename='change_session', content_type__app_label='program'))
        payload['expected_start'] = '10:00'
        self.assertEqual(self.client.post(url, json.dumps(payload), content_type='application/json').status_code, 403)

    def test_dragging_session_to_another_day_and_venue(self):
        first_venue = Venue.objects.create(name='A会場', annual_meeting=self.meeting)
        second_venue = Venue.objects.create(name='B会場', annual_meeting=self.meeting)
        self.session.date = date(2026, 9, 19)
        self.session.venue = first_venue
        self.session.save(update_fields=['date', 'venue'])
        self.move(self.first, self.session.pk, [self.first.pk])
        self.first.refresh_from_db()
        self.first.start_time = time(10, 0)
        self.first.end_time = time(10, 20)
        self.first.save(update_fields=['start_time', 'end_time'])
        response = self.client.post(reverse('move_session_time', args=[2026]),
            json.dumps({'session_id': self.session.pk, 'date': '2026-09-20',
                        'venue_id': second_venue.pk, 'start_time': '11:00',
                        'expected_date': '2026-09-19', 'expected_venue_id': first_venue.pk,
                        'expected_start': '10:00', 'expected_duration': 20}),
            content_type='application/json')
        self.assertEqual(response.status_code, 200)
        self.session.refresh_from_db()
        self.first.refresh_from_db()
        self.assertEqual((self.session.date, self.session.venue, self.session.start_time, self.session.end_time),
                         (date(2026, 9, 20), second_venue, time(11, 0), time(11, 20)))
        self.assertEqual((self.first.start_time, self.first.end_time), (time(11, 0), time(11, 20)))
        page = self.client.get(reverse('timetable', args=[2026]))
        days = page.context['days']
        self.assertEqual([venue['name'] for venue in days[0]['venues']],
                         [venue['name'] for venue in days[1]['venues']])
        self.assertEqual(len(days[0]['sessions']), 0)
        self.assertEqual(len(days[1]['sessions']), 1)
        invalid = self.client.post(reverse('move_session_time', args=[2026]),
            json.dumps({'session_id': self.session.pk, 'date': '2026-09-22',
                        'venue_id': second_venue.pk, 'start_time': '11:00',
                        'expected_date': '2026-09-20', 'expected_venue_id': second_venue.pk,
                        'expected_start': '11:00', 'expected_duration': 20}),
            content_type='application/json')
        self.assertEqual(invalid.status_code, 400)

    def test_cannot_move_session_to_another_meetings_room(self):
        other = AnnualMeeting.objects.create(name='別の年会', abbreviation='PASJ2027',
            start_date=date(2027, 1, 1), end_date=date(2027, 1, 2), location='大阪')
        room = Venue.objects.create(name='大会議室', annual_meeting=other)
        self.session.date = date(2026, 9, 19)
        self.session.save(update_fields=['date'])
        response = self.client.post(reverse('move_session_time', args=[self.meeting.year]),
            json.dumps({'session_id': self.session.pk, 'date': '2026-09-19',
                        'venue_id': room.pk, 'start_time': '11:00',
                        'expected_start': '10:00', 'expected_duration': 30}),
            content_type='application/json')
        self.assertEqual(response.status_code, 400)

    def test_rejects_stale_order(self):
        response = self.move(self.first, self.session.pk, [self.first.pk, self.second.pk])
        self.assertEqual(response.status_code, 409)
        self.first.refresh_from_db()
        self.assertIsNone(self.first.session_id)

    def test_requires_change_permission(self):
        self.user.user_permissions.clear()
        self.assertEqual(self.move(self.first, self.session.pk, [self.first.pk]).status_code, 403)

    def test_board_displays_cards(self):
        self.first.presentation_format = '口頭発表'
        self.first.save(update_fields=['presentation_format'])
        self.second.presentation_format = 'ポスター発表'
        self.second.save(update_fields=['presentation_format'])
        self.first.category_first = '加速器技術'
        self.first.category_second = 'ビーム物理'
        self.first.save(update_fields=['category_first', 'category_second'])
        self.second.category_first = '加速器技術'
        self.second.save(update_fields=['category_first'])
        response = self.client.get(reverse('organize', args=[self.meeting.year]))
        self.assertContains(response, '第一演題')
        self.assertContains(response, '加速器')
        self.assertContains(response, '<section class="column unassigned">')
        self.assertContains(response, '<label for="format-filter">発表形式</label>')
        self.assertContains(response, '<option value="format:口頭発表">口頭発表</option>')
        self.assertContains(response, '<option value="format:ポスター発表">ポスター発表</option>')
        self.assertContains(response, 'data-format="口頭発表"')
        self.assertContains(response, '<select id="category-filter">')
        self.assertContains(response, '<option value="加速器技術">加速器技術</option>', count=1)
        self.assertContains(response, '<option value="ビーム物理">ビーム物理</option>')
        self.assertContains(response, 'data-category-first="加速器技術" data-category-second="ビーム物理"')
        self.assertContains(response, '第1希望: 加速器技術')
        self.assertContains(response, '第2希望: ビーム物理')
        self.assertContains(response, 'class="edit-presentation"')
        self.assertNotContains(response, reverse('admin:program_presentation_change', args=[self.first.pk]))
        self.assertContains(response, 'src="/static/program/organize.js?v=10"')
        self.assertContains(response, 'data-move-url="/organize/move/"')

    def test_presentation_edit_popup_saves_and_validates(self):
        url = reverse('edit_presentation', args=[self.first.pk])
        self.assertContains(self.client.get(url), 'id="presentation-edit-form"')
        invalid = self.client.post(url, {'title': '', 'status': Presentation.Status.ACTIVE})
        self.assertEqual(invalid.status_code, 400)
        self.first.refresh_from_db()
        self.assertEqual(self.first.title, '第一演題')
        saved = self.client.post(url, {
            'title': '変更後の演題', 'title_en': 'Updated talk',
            'category_first': '加速器', 'category_second': 'ビーム',
            'presentation_format': '口頭発表', 'status': Presentation.Status.ACTIVE,
            'organizer_note': '確認済み',
        })
        self.assertEqual(saved.status_code, 200)
        self.first.refresh_from_db()
        self.assertEqual((self.first.title, self.first.category_first, self.first.category_second),
                         ('変更後の演題', '加速器', 'ビーム'))
        self.user.user_permissions.remove(Permission.objects.get(codename='change_presentation', content_type__app_label='program'))
        self.assertEqual(self.client.get(url).status_code, 403)
        self.assertEqual(self.client.post(url, {'title': '再変更'}).status_code, 403)

    def test_session_cards_can_be_reordered(self):
        other = Session.objects.create(name='ビーム', annual_meeting=self.meeting)
        url = reverse('reorder_sessions', args=[self.meeting.year])
        response = self.client.post(url, json.dumps({'order': [other.pk, self.session.pk]}),
                                    content_type='application/json')
        self.assertEqual(response.status_code, 200)
        board = self.client.get(reverse('organize', args=[self.meeting.year]))
        self.assertContains(board, 'data-reorder-url="/organize/2026/reorder-sessions/"')
        self.assertLess(board.content.index(b'data-session-id="' + str(other.pk).encode()),
                        board.content.index(b'data-session-id="' + str(self.session.pk).encode()))
        invalid = self.client.post(url, json.dumps({'order': [self.session.pk]}),
                                   content_type='application/json')
        self.assertEqual(invalid.status_code, 409)
        self.user.user_permissions.remove(Permission.objects.get(codename='change_session', content_type__app_label='program'))
        denied = self.client.post(url, json.dumps({'order': [self.session.pk, other.pk]}),
                                  content_type='application/json')
        self.assertEqual(denied.status_code, 403)

    def test_oral_session_reserves_capacity_and_rejects_extra_talk(self):
        invalid = self.client.post(reverse('create_session', args=[2026]), {
            'name': '定員なし', 'kind': Session.Kind.ORAL,
            'date': '2026-09-19', 'start_time': '11:00',
        })
        self.assertEqual(invalid.status_code, 200)
        self.assertContains(invalid, '講演数を1件以上指定してください。')
        form = SessionForm(data={
            'name': '口頭枠', 'annual_meeting': self.meeting.pk, 'kind': Session.Kind.ORAL,
            'date': '2026-09-19', 'start_time': '11:00',
            'minutes_per_presentation': 20, 'talk_limit': 2,
        }, meeting_id=self.meeting.pk)
        self.assertTrue(form.is_valid(), form.errors)
        oral = form.save()
        self.assertEqual(oral.end_time, time(11, 40))
        days, _ = build_timetable(self.meeting)
        oral_block = next(block for day in days for block in day['sessions'] if block['session'].pk == oral.pk)
        self.assertEqual(oral_block['duration'], 40)
        self.first.presentation_format = '口頭発表 [Oral]'
        self.first.save(update_fields=['presentation_format'])
        self.second.presentation_format = '口頭発表 [Oral]'
        self.second.save(update_fields=['presentation_format'])
        self.assertEqual(self.move(self.first, oral.pk, [self.first.pk]).status_code, 200)
        mismatched_edit = self.client.post(reverse('edit_presentation', args=[self.first.pk]), {
            'title': self.first.title, 'presentation_format': 'ポスター発表 [Poster]',
            'status': Presentation.Status.ACTIVE,
        })
        self.assertEqual(mismatched_edit.status_code, 400)
        self.assertContains(mismatched_edit, '発表形式がセッションと一致しません。', status_code=400)
        self.assertEqual(self.move(self.second, oral.pk, [self.first.pk, self.second.pk]).status_code, 200)
        third = Presentation.objects.create(annual_meeting=self.meeting, submission_number='A3', title='第三演題',
                                             presentation_format='口頭発表 [Oral]')
        full = self.move(third, oral.pk, [self.first.pk, self.second.pk, third.pk])
        self.assertEqual(full.status_code, 400)
        self.assertIn('満員', full.json()['error'])
        poster_talk = Presentation.objects.create(annual_meeting=self.meeting, submission_number='A4', title='ポスター演題',
                                                   presentation_format='ポスター発表 [Poster]')
        mismatch = self.move(poster_talk, oral.pk, [self.first.pk, self.second.pk, poster_talk.pk])
        self.assertEqual(mismatch.status_code, 400)
        self.first.status = Presentation.Status.WITHDRAWN
        self.first.save(update_fields=['status'])
        self.assertEqual(self.move(third, oral.pk,
                                   [self.first.pk, self.second.pk, third.pk]).status_code, 400)
        oral.refresh_from_db()
        self.assertEqual(oral.end_time, time(11, 40))

    def test_facility_report_appears_in_two_poster_slots(self):
        poster_form = SessionForm(data={
            'name': 'ポスター前半', 'annual_meeting': self.meeting.pk,
            'kind': Session.Kind.POSTER, 'date': '2026-09-19',
            'start_time': '10:00', 'slot_duration_minutes': 60,
        }, meeting_id=self.meeting.pk)
        self.assertTrue(poster_form.is_valid(), poster_form.errors)
        poster_one = poster_form.save()
        poster_two = Session.objects.create(name='ポスター後半', kind=Session.Kind.POSTER,
            annual_meeting=self.meeting, date=date(2026, 9, 20), start_time=time(13, 0),
            slot_duration_minutes=90)
        report_data = {
            'name': '施設報告', 'annual_meeting': self.meeting.pk,
            'kind': Session.Kind.FACILITY_REPORT,
            'poster_session_one': poster_one.pk, 'poster_session_two': poster_two.pk,
        }
        form = SessionForm(data=report_data, meeting_id=self.meeting.pk)
        self.assertTrue(form.is_valid(), form.errors)
        created = self.client.post(reverse('create_session', args=[2026]), report_data)
        self.assertRedirects(created, reverse('organize', args=[2026]))
        report = Session.objects.get(name='施設報告')
        self.first.presentation_format = '施設技術報告ポスター [Status report]'
        self.first.save(update_fields=['presentation_format'])
        self.assertEqual(self.move(self.first, report.pk, [self.first.pk]).status_code, 200)
        days, _ = build_timetable(self.meeting)
        rows = [row for day in days for block in day['sessions'] for row in block['talk_rows']
                if row['talk'].pk == self.first.pk]
        self.assertEqual([(row['start'], row['end']) for row in rows],
                         [('10:00', '11:00'), ('13:00', '14:30')])
        self.assertEqual(report.end_time, None)
        poster_one.refresh_from_db()
        poster_two.refresh_from_db()
        self.assertEqual((poster_one.end_time, poster_two.end_time), (time(11, 0), time(14, 30)))
        poster_one.full_clean()
        poster_one.kind = Session.Kind.OTHER
        with self.assertRaises(ValidationError):
            poster_one.full_clean()
        poster_one.kind = Session.Kind.POSTER
        duplicate = SessionForm(data={
            'name': '誤った施設報告', 'annual_meeting': self.meeting.pk,
            'kind': Session.Kind.FACILITY_REPORT, 'minutes_per_presentation': 20,
            'poster_session_one': poster_one.pk, 'poster_session_two': poster_one.pk,
        }, meeting_id=self.meeting.pk)
        self.assertFalse(duplicate.is_valid())
        other_meeting = AnnualMeeting.objects.create(name='別年会', abbreviation='PASJ2027',
            start_date=date(2027, 1, 1), end_date=date(2027, 1, 2), location='大阪')
        other_poster = Session.objects.create(name='別年会ポスター', kind=Session.Kind.POSTER,
            annual_meeting=other_meeting, slot_duration_minutes=60)
        cross_meeting = SessionForm(data={
            'name': '誤った施設報告', 'annual_meeting': self.meeting.pk,
            'kind': Session.Kind.FACILITY_REPORT, 'minutes_per_presentation': 20,
            'poster_session_one': poster_one.pk, 'poster_session_two': other_poster.pk,
        }, meeting_id=self.meeting.pk)
        self.assertFalse(cross_meeting.is_valid())
        second_talk = Presentation.objects.create(annual_meeting=self.meeting, submission_number='A3', title='追加報告',
            presentation_format='施設技術報告ポスター [Status report]')
        self.assertEqual(self.move(second_talk, report.pk, [self.first.pk, second_talk.pk]).status_code, 200)
        poster_one.refresh_from_db()
        self.assertEqual(poster_one.end_time, time(11, 0))
        moved = self.client.post(reverse('move_session_time', args=[2026]),
            json.dumps({'session_id': poster_one.pk, 'start_time': '11:00',
                        'expected_start': '10:00', 'expected_duration': 60}),
            content_type='application/json')
        self.assertEqual(moved.status_code, 200)
        self.assertEqual(moved.json()['end_time'], '12:00')
        self.second.presentation_format = 'ポスター発表 [Poster]'
        self.second.save(update_fields=['presentation_format'])
        self.assertEqual(self.move(self.second, poster_one.pk, [self.second.pk]).status_code, 200)
        extra_poster = Presentation.objects.create(annual_meeting=self.meeting, submission_number='A4', title='追加ポスター',
            presentation_format='ポスター発表 [Poster]')
        self.assertEqual(self.move(extra_poster, poster_one.pk,
                                   [self.second.pk, extra_poster.pk]).status_code, 200)
        poster_one.refresh_from_db()
        self.assertEqual(poster_one.end_time, time(12, 0))


class AnnualMeetingTests(TestCase):
    def setUp(self):
        self.meeting = AnnualMeeting.objects.create(
            name='第1回年会', abbreviation='PASJ2026', start_date=date(2026, 9, 19),
            end_date=date(2026, 9, 21), location='東京国際会議場',
        )

    def test_session_date_choices_and_validation(self):
        form = SessionForm()
        self.assertEqual([value for value, _ in form.fields['date'].choices],
                         ['', '2026-09-19', '2026-09-20', '2026-09-21'])
        valid = SessionForm(data={'name': '加速器', 'annual_meeting': self.meeting.pk,
                                  'kind': Session.Kind.ORAL, 'date': '2026-09-20',
                                  'start_time': '10:00', 'talk_limit': '3',
                                  'minutes_per_presentation': '15'})
        self.assertTrue(valid.is_valid(), valid.errors)
        invalid = SessionForm(data={'name': '加速器', 'annual_meeting': self.meeting.pk,
                                    'kind': Session.Kind.ORAL, 'date': '2026-09-22',
                                    'start_time': '10:00', 'talk_limit': '3',
                                    'minutes_per_presentation': '15'})
        self.assertFalse(invalid.is_valid())
        session = Session(name='加速器', annual_meeting=self.meeting, date=date(2026, 9, 22))
        with self.assertRaises(ValidationError):
            session.full_clean()

    def test_meeting_date_order(self):
        meeting = AnnualMeeting(name='逆転', start_date=date(2026, 9, 21),
                                end_date=date(2026, 9, 19), location='東京')
        with self.assertRaises(ValidationError):
            meeting.full_clean()
        meeting.abbreviation = 'PASJ2026'
        with self.assertRaises(ValidationError):
            meeting.full_clean()

    def test_abbreviation_is_unique_and_url_safe(self):
        meeting = AnnualMeeting(name='別の年会', abbreviation='bad/path',
                                start_date=date(2027, 1, 1), end_date=date(2027, 1, 2), location='大阪')
        with self.assertRaises(ValidationError):
            meeting.full_clean()

    def test_meeting_year_is_unique_in_admin_and_database(self):
        duplicate = AnnualMeeting(name='同年の年会', abbreviation='ANOTHER2026',
            start_date=date(2026, 12, 1), end_date=date(2026, 12, 2), location='大阪')
        with self.assertRaises(ValidationError) as error:
            duplicate.full_clean()
        self.assertIn('2026年の年会は既に登録されています。', str(error.exception))
        with self.assertRaises(IntegrityError), transaction.atomic():
            duplicate.save()
        admin_user = get_user_model().objects.create_superuser('administrator', 'admin@example.com', 'secret')
        self.client.force_login(admin_user)
        response = self.client.post(reverse('admin:program_annualmeeting_add'), {
            'name': '同年の年会', 'abbreviation': 'ANOTHER2026',
            'start_date': '2026-12-01', 'end_date': '2026-12-02', 'location': '大阪',
            'rooms-TOTAL_FORMS': '0', 'rooms-INITIAL_FORMS': '0',
            'rooms-MIN_NUM_FORMS': '0', 'rooms-MAX_NUM_FORMS': '1000',
        })
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, '2026年の年会は既に登録されています。')
        self.assertEqual(AnnualMeeting.objects.count(), 1)

    def test_rooms_are_scoped_to_meeting(self):
        other = AnnualMeeting.objects.create(name='別の年会', abbreviation='PASJ2027',
            start_date=date(2027, 1, 1), end_date=date(2027, 1, 2), location='大阪')
        room = Venue.objects.create(name='大会議室', annual_meeting=self.meeting)
        other_room = Venue.objects.create(name='大会議室', annual_meeting=other)
        form = SessionForm(meeting_id=self.meeting.pk)
        self.assertEqual(list(form.fields['venue'].queryset), [room])
        invalid = SessionForm(data={'name': '別年会の部屋', 'annual_meeting': self.meeting.pk,
                                    'venue': other_room.pk}, meeting_id=self.meeting.pk)
        self.assertFalse(invalid.is_valid())
        session = Session(name='別年会の部屋', annual_meeting=self.meeting, venue=other_room)
        with self.assertRaises(ValidationError):
            session.full_clean()

    def test_organize_url_selects_meeting_for_session_creation(self):
        user = get_user_model().objects.create_user('editor', password='secret', is_staff=True)
        user.user_permissions.add(*Permission.objects.filter(content_type__app_label='program'))
        self.client.force_login(user)
        AnnualMeeting.objects.create(name='別の年会', abbreviation='PASJ2027', start_date=date(2027, 1, 1),
                                             end_date=date(2027, 1, 2), location='大阪')
        response = self.client.get(reverse('organize', args=[2026]))
        self.assertContains(response, '第1回年会 編成ページ')
        self.assertContains(response, 'value="2026-09-20"')
        self.assertNotContains(response, 'value="2027-01-01"')
        response = self.client.post(reverse('create_session', args=[2026]), {
            'name': '新規セッション', 'annual_meeting': '2',
            'kind': Session.Kind.ORAL, 'talk_limit': '2',
            'date': '2026-09-20', 'start_time': '10:00',
            'minutes_per_presentation': '20',
        })
        self.assertRedirects(response, reverse('organize', args=[2026]))
        self.assertEqual(Session.objects.get(name='新規セッション').annual_meeting, self.meeting)
        index = self.client.get(reverse('organize_index'))
        self.assertContains(index, '/2026/')
        self.assertContains(index, '<strong>第1回年会（PASJ2026）</strong>', html=True)
        self.assertNotContains(index, '東京国際会議場　/2026/')
        self.assertEqual(reverse('organize', args=[2026]), '/organize/2026/')
        self.assertEqual(reverse('timetable', args=[2026]), '/2026/')
        self.assertEqual(self.client.get('/organize/2026/').status_code, 200)
        legacy = Session.objects.create(name='古いセッション')
        self.assertContains(self.client.get(reverse('organize_index')), '年会未設定のセッション')
        self.assertContains(self.client.get(reverse('organize_legacy')), legacy.name)


class ProceedingsTests(TestCase):
    def setUp(self):
        from tempfile import TemporaryDirectory
        self.media = TemporaryDirectory()
        self.addCleanup(self.media.cleanup)
        from django.test import override_settings
        override = override_settings(PROCEEDINGS_ROOT=self.media.name,
                                     PROCEEDINGS_PUBLISH_ROOT=self.media.name + '/published')
        override.enable()
        self.addCleanup(override.disable)
        self.user = get_user_model().objects.create_user('proceedings-editor')
        self.user.user_permissions.add(*Permission.objects.filter(
            content_type__app_label='program', codename__in=['view_presentation', 'change_presentation']))
        self.client.force_login(self.user)
        self.meeting = AnnualMeeting.objects.create(name='年会2027', abbreviation='P2027',
            start_date=date(2027, 9, 1), end_date=date(2027, 9, 3))
        self.other = AnnualMeeting.objects.create(name='年会2028', abbreviation='P2028',
            start_date=date(2028, 9, 1), end_date=date(2028, 9, 3))
        self.talk = Presentation.objects.create(annual_meeting=self.meeting, submission_number='1',
            program_number='FRP001', title='対象演題')
        self.other_talk = Presentation.objects.create(annual_meeting=self.other, submission_number='1',
            program_number='FRP001', title='別年会の演題')
        self.talk.authors.create(position=1, is_presenter=True, family_name='講演', given_name='太郎')
        self.url = reverse('procgen', args=[2027])

    def upload(self, name='FRP001.pdf', content=b'%PDF-1.4\n%%EOF\n'):
        from django.core.files.uploadedfile import SimpleUploadedFile
        return self.client.post(self.url, {'file': SimpleUploadedFile(name, content, content_type='application/pdf')})

    def test_index_list_and_year_isolation(self):
        self.assertContains(self.client.get(reverse('procgen_index')), self.url)
        response = self.client.get(self.url)
        for value in ['対象演題', 'FRP001', '講演 太郎', '未アップロード']:
            self.assertContains(response, value)
        self.assertNotContains(response, '別年会の演題')
        self.assertEqual(self.client.get(reverse('procgen', args=[2029])).status_code, 404)

    def test_upload_replace_download_and_renumber(self):
        self.assertRedirects(self.upload(), self.url)
        self.talk.refresh_from_db()
        first_name = self.talk.proceedings_file.name
        self.other_talk.refresh_from_db()
        self.assertFalse(self.other_talk.proceedings_file)
        self.assertContains(self.client.get(self.url), 'dot uploaded')
        replacement = b'%PDF-1.7\n%replacement\n%%EOF\n'
        self.assertRedirects(self.upload(content=replacement), self.url)
        self.talk.refresh_from_db()
        self.assertEqual(first_name, '2027/FRP001.pdf')
        self.assertEqual(self.talk.proceedings_file.name, first_name)
        self.assertEqual(self.talk.proceedings_file.path, self.media.name + '/2027/FRP001.pdf')
        Presentation.objects.filter(pk=self.talk.pk).update(program_number='FRP002', status='withdrawn')
        response = self.client.get(reverse('proceedings_pdf', args=[2027, 'FRP002']))
        self.assertEqual(b''.join(response.streaming_content), replacement)
        self.assertIn('FRP002.pdf', response['Content-Disposition'])
        self.assertContains(self.client.get(self.url), '発表取り消し')
        self.assertContains(self.client.get(self.url), 'dot uploaded')
        self.assertEqual(self.client.get(reverse('proceedings_pdf', args=[2028, 'FRP002'])).status_code, 404)

    def test_invalid_uploads_leave_existing_file_unchanged(self):
        self.upload()
        self.talk.refresh_from_db()
        original = self.talk.proceedings_file.name
        for name, content in [('FRP001.txt', b'%PDF-1.4'), ('FRP001.pdf', b'not a PDF'),
                              ('UNKNOWN.pdf', b'%PDF-1.4'), ('FRP001.PDF', b'%PDF-1.4')]:
            with self.subTest(name=name, content=content):
                response = self.upload(name, content)
                self.assertTrue(response.context['form'].errors)
                self.talk.refresh_from_db()
                self.assertEqual(self.talk.proceedings_file.name, original)
        self.assertTrue(self.client.post(self.url).context['form'].errors)

    def test_permissions_and_csrf(self):
        from django.test import Client
        csrf_client = Client(enforce_csrf_checks=True)
        csrf_client.force_login(self.user)
        self.assertEqual(csrf_client.post(self.url).status_code, 403)
        self.user.user_permissions.clear()
        self.assertEqual(self.client.get(self.url).status_code, 403)
        self.assertEqual(self.client.get(reverse('procgen_index')).status_code, 403)
        self.user.user_permissions.add(Permission.objects.get(
            content_type__app_label='program', codename='view_presentation'))
        self.assertEqual(self.client.get(self.url).status_code, 200)
        self.assertNotContains(self.client.get(self.url), 'id="proceedings-upload"')
        self.assertEqual(self.upload().status_code, 403)
        self.client.logout()
        self.assertEqual(self.client.get(self.url).status_code, 302)
        self.assertEqual(self.upload().status_code, 302)
        self.assertEqual(self.client.get(reverse('proceedings_pdf', args=[2027, 'FRP002'])).status_code, 302)

    def test_renumbered_file_collision_is_rejected(self):
        self.upload()
        Presentation.objects.filter(pk=self.talk.pk).update(program_number='FRP002')
        Presentation.objects.create(annual_meeting=self.meeting, submission_number='2',
                                    program_number='FRP001', title='新しい演題')
        response = self.upload()
        self.assertTrue(response.context['form'].errors)
        self.assertContains(response, '再採番前の別演題')

    def test_legacy_file_is_replaced_with_code_path(self):
        from django.core.files.base import ContentFile
        storage = self.talk.proceedings_file.storage
        legacy_name = storage.save('proceedings/1/273/legacy.pdf', ContentFile(b'%PDF-1.4\n%%EOF'))
        Presentation.objects.filter(pk=self.talk.pk).update(proceedings_file=legacy_name)
        self.assertRedirects(self.upload(), self.url)
        self.talk.refresh_from_db()
        self.assertEqual(self.talk.proceedings_file.name, '2027/FRP001.pdf')
        self.assertFalse(storage.exists(legacy_name))

    def test_multiple_pdfs_are_saved_to_matching_presentations(self):
        from django.core.files.uploadedfile import SimpleUploadedFile
        second = Presentation.objects.create(annual_meeting=self.meeting, submission_number='2',
                                             program_number='FRP002', title='第二演題')
        response = self.client.post(self.url, {'file': [
            SimpleUploadedFile('FRP001.pdf', b'%PDF-1.4\nfirst'),
            SimpleUploadedFile('FRP002.pdf', b'%PDF-1.4\nsecond'),
        ]})
        self.assertRedirects(response, self.url)
        for talk, expected in [(self.talk, b'%PDF-1.4\nfirst'), (second, b'%PDF-1.4\nsecond')]:
            talk.refresh_from_db()
            with talk.proceedings_file.open('rb') as pdf:
                self.assertEqual(pdf.read(), expected)
        self.other_talk.refresh_from_db()
        self.assertFalse(self.other_talk.proceedings_file)
        self.assertContains(self.client.get(self.url), 'multiple')
        self.assertContains(self.client.get(self.url), 'pdf-drop-zone')

    def test_invalid_batch_does_not_replace_existing_pdf(self):
        from django.core.files.uploadedfile import SimpleUploadedFile
        self.upload(content=b'%PDF-1.4\noriginal')
        for invalid_name, invalid_content in [('UNKNOWN.pdf', b'%PDF-1.4'),
                                               ('FRP002.pdf', b'not PDF'),
                                               ('FRP001.pdf', b'%PDF-1.4\nduplicate')]:
            with self.subTest(name=invalid_name):
                response = self.client.post(self.url, {'file': [
                    SimpleUploadedFile('FRP001.pdf', b'%PDF-1.4\nreplacement'),
                    SimpleUploadedFile(invalid_name, invalid_content),
                ]})
                self.assertTrue(response.context['form'].errors)
                self.assertContains(response, invalid_name)
                self.talk.refresh_from_db()
                with self.talk.proceedings_file.open('rb') as pdf:
                    self.assertEqual(pdf.read(), b'%PDF-1.4\noriginal')


class TimetablePublicationTests(TestCase):
    setUp = OrganizerTests.setUp

    def test_toggle_controls_public_routes_and_preserves_editor_access(self):
        url = reverse('set_timetable_publication', args=[2026])
        response = self.client.post(url, {'published': 'false'})
        self.assertRedirects(response, reverse('organize', args=[2026]))
        self.meeting.refresh_from_db()
        self.assertFalse(self.meeting.timetable_published)
        self.assertContains(self.client.get(reverse('organize', args=[2026])), 'aria-checked="false"')
        self.assertContains(self.client.get(reverse('organize', args=[2026]) + '?tab=timetable'), 'aria-checked="false"')
        anonymous = self.client_class()
        self.assertNotContains(self.client.get(reverse('timetable_index')), '/2026/')
        for route in ['timetable', 'timetable_legacy']:
            for client in [anonymous, self.client]:
                pending = client.get(reverse(route, args=[2026]))
                self.assertContains(pending, 'プログラムが確定するまでお待ちください。')
                self.assertTemplateUsed(pending, 'program/timetable_pending.html')
                self.assertNotContains(pending, self.first.title)
                self.assertNotContains(pending, self.session.name)
                self.assertNotIn('days', pending.context)
                self.assertIn('no-store', pending['Cache-Control'])
        self.assertEqual(anonymous.get(reverse('timetable', args=[2099])).status_code, 404)
        self.assertRedirects(self.client.post(url, {'published': 'true', 'tab': 'timetable'}),
                             reverse('organize', args=[2026]) + '?tab=timetable')
        self.assertContains(self.client.get(reverse('timetable_index')), '/2026/')
        response = anonymous.get(reverse('timetable', args=[2026]))
        self.assertEqual(response.status_code, 200)
        self.assertIn('no-store', response['Cache-Control'])
        self.assertNotContains(response, 'role="switch"')

    def test_permissions_input_validation_and_csrf(self):
        from django.test import Client
        url = reverse('set_timetable_publication', args=[2026])
        self.assertEqual(self.client.get(url).status_code, 405)
        self.assertEqual(self.client.post(url, {'published': 'invalid'}).status_code, 400)
        csrf_client = Client(enforce_csrf_checks=True)
        csrf_client.force_login(self.user)
        self.assertEqual(csrf_client.post(url, {'published': 'false'}).status_code, 403)
        self.user.user_permissions.remove(Permission.objects.get(
            content_type__app_label='program', codename='change_annualmeeting'))
        self.assertNotContains(self.client.get(reverse('organize', args=[2026])), 'role="switch"')
        self.assertEqual(self.client.post(url, {'published': 'false'}).status_code, 403)
        self.client.logout()
        self.assertEqual(self.client.post(url, {'published': 'false'}).status_code, 302)
        self.meeting.refresh_from_db()
        self.assertTrue(self.meeting.timetable_published)

    def test_new_meetings_are_private_and_toggle_is_scoped(self):
        other = AnnualMeeting.objects.create(name='新規年会', abbreviation='NEW',
            start_date=date(2027, 9, 1), end_date=date(2027, 9, 3))
        self.assertFalse(other.timetable_published)
        self.client.post(reverse('set_timetable_publication', args=[2027]), {'published': 'true'})
        self.client.post(reverse('set_timetable_publication', args=[2026]), {'published': 'false'})
        other.refresh_from_db()
        self.assertTrue(other.timetable_published)


class AccountTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_superuser(
            'account-editor', 'editor@example.com', 'original-password-834')
        self.meeting = AnnualMeeting.objects.create(name='認証テスト年会', abbreviation='AUTH',
            start_date=date(2026, 9, 19), end_date=date(2026, 9, 21), location='東京')

    def test_top_page_requires_login_and_returns_after_login(self):
        self.assertRedirects(self.client.get('/'), '/login/?next=/')
        self.assertRedirects(self.client.post('/login/?next=/', {
            'username': self.user.username, 'password': 'original-password-834',
        }), '/')
        self.assertTemplateUsed(self.client.get('/'), 'program/organize_index.html')
        self.assertEqual(reverse('organize_index'), '/')
        self.assertContains(self.client.get('/'), '/organize/2026/')
        self.assertRedirects(self.client.get('/organize/'), '/')

    def test_account_menu_and_post_only_logout(self):
        from django.test import Client
        client = Client(enforce_csrf_checks=True)
        client.force_login(self.user)
        for url in ['/', '/organize/2026/', '/organize/2026/?tab=timetable',
                    '/organize/legacy-sessions/', '/procgen/', '/procgen/2026/']:
            with self.subTest(url=url):
                response = client.get(url)
                self.assertContains(response, 'ユーザー：account-editor')
                self.assertContains(response, 'action="/logout/"')
        self.assertEqual(client.get(reverse('logout')).status_code, 405)
        self.assertEqual(client.post(reverse('logout')).status_code, 403)
        self.assertRedirects(client.post(reverse('logout'), {
            'csrfmiddlewaretoken': client.cookies['csrftoken'].value}), '/',
            fetch_redirect_response=False)
        self.assertRedirects(client.get('/'), '/login/?next=/')
        self.assertNotIn('_auth_user_id', client.session)
        response = client.get('/organize/', follow=True)
        self.assertEqual(response.redirect_chain, [('/', 302), ('/login/?next=/', 302)])

    def reset_link(self):
        import re
        from django.core import mail
        response = self.client.post(reverse('password_reset'), {'email': self.user.email})
        self.assertRedirects(response, reverse('password_reset_done'))
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, [self.user.email])
        return re.search(r'http://testserver(/reset/\S+)', mail.outbox[0].body).group(1)

    def test_reset_email_change_login_and_single_use(self):
        self.assertContains(self.client.get(reverse('login')), reverse('password_reset'))
        link = self.reset_link()
        confirmation = self.client.get(link)
        self.assertEqual(confirmation.status_code, 302)
        form_url = confirmation.url
        self.assertContains(self.client.get(form_url), '新しいパスワードを設定')
        invalid = self.client.post(form_url, {'new_password1': 'short', 'new_password2': 'different'})
        self.assertTrue(invalid.context['form'].errors)
        self.user.refresh_from_db()
        self.assertTrue(self.user.check_password('original-password-834'))
        response = self.client.post(form_url, {
            'new_password1': 'replacement-password-752!', 'new_password2': 'replacement-password-752!'})
        self.assertRedirects(response, reverse('password_reset_complete'))
        self.assertFalse(self.client.login(username=self.user.username, password='original-password-834'))
        self.assertTrue(self.client.login(username=self.user.username, password='replacement-password-752!'))
        self.client.logout()
        self.assertContains(self.client.get(link), 'リンクが無効です')

    def test_unknown_and_inactive_email_do_not_send(self):
        from django.core import mail
        self.user.is_active = False
        self.user.save()
        for email in ['unknown@example.com', self.user.email]:
            response = self.client.post(reverse('password_reset'), {'email': email})
            self.assertRedirects(response, reverse('password_reset_done'))
        self.assertEqual(len(mail.outbox), 0)

    def test_expired_and_invalid_links(self):
        from django.contrib.auth.tokens import default_token_generator
        link = self.reset_link()
        with patch.object(default_token_generator, '_num_seconds', return_value=10**12):
            self.assertContains(self.client.get(link), 'リンクが無効です')
        self.assertContains(self.client.get('/reset/invalid/invalid/'), 'リンクが無効です')

    def test_reset_request_requires_csrf(self):
        from django.test import Client
        client = Client(enforce_csrf_checks=True)
        self.assertEqual(client.post(reverse('password_reset'), {'email': self.user.email}).status_code, 403)


class ProceedingsBuildTests(TestCase):
    setUp = ProceedingsTests.setUp

    def pdf_bytes(self, pages=1):
        import pymupdf
        with pymupdf.open() as doc:
            for index in range(pages):
                page = doc.new_page()
                page.insert_text((60, 100), f'Original body {index}')
            return doc.tobytes()

    def assign(self, talk, order=1):
        session, _ = Session.objects.get_or_create(annual_meeting=self.meeting, name='PDF session',
            defaults={'date': self.meeting.start_date})
        Presentation.objects.filter(pk=talk.pk).update(session=session, session_order=order)

    def save_pdf(self, talk, data):
        from django.core.files.base import ContentFile
        talk.proceedings_file.save(f'{talk.program_number}.pdf', ContentFile(data), save=False)
        Presentation.objects.filter(pk=talk.pk).update(proceedings_file=talk.proceedings_file.name)

    def build(self, **kwargs):
        options = dict(action='build', volume='PASJ2027', header1='Proceedings of PASJ',
                       header2='September 1 - 3, 2027, Tokyo', start_page=10)
        options.update(kwargs)
        return self.client.post(self.url, options)

    def publish(self):
        return self.client.post(self.url, {'action': 'publish'})

    def metadata(self, **kwargs):
        data = dict(action='metadata', title='PASJ2027 Proceedings',
                    pdfBaseURL='https://example.org/PDF', disclosure='2028年3月17日 公開',
                    copyrightNotice='著作権表示')
        data.update(kwargs)
        return self.client.post(self.url, data)

    def test_metadata_uses_published_snapshot(self):
        self.assign(self.talk)
        missing = Presentation.objects.create(annual_meeting=self.meeting, submission_number='2',
            program_number='ZZ02', title='PDFなし')
        self.assign(missing, 2)
        self.save_pdf(self.talk, self.pdf_bytes(2))
        self.build()
        self.assertContains(self.metadata(), 'メタデータ付きの公開済みPDFがありません')
        self.publish()
        response = self.metadata()
        self.assertEqual(response['Content-Type'], 'application/json; charset=utf-8')
        self.assertIn('proceedings_2027.json', response['Content-Disposition'])
        data = response.json()
        self.assertEqual(set(data), {'year', 'title', 'pdfBaseURL', 'disclosure', 'copyrightNotice', 'records'})
        self.assertEqual(data['year'], '2027')
        self.assertEqual(data['pdfBaseURL'], 'https://example.org/PDF')
        from .proceedings_publish import publication_disclosure
        self.assertEqual(data['disclosure'], publication_disclosure(2027))
        self.assertEqual([(r['index'], r['talk_id'], r['start_page'], r['pdf_path'])
                          for r in data['records']],
                         [(1, 'FRP001', 10, 'FRP001.pdf'), (2, 'ZZ02', None, None)])
        self.assertEqual(data['records'][0]['title_ja'], '対象演題')
        self.assertEqual(data['records'][0]['coauthors'][0]['last_name'], '講演')
        Presentation.objects.filter(pk=self.talk.pk).update(title='変更後')
        self.build(start_page=20)
        self.assertEqual(self.metadata().json(), data)
        self.publish()
        updated = self.metadata().json()['records'][0]
        self.assertEqual(updated['start_page'], 20)
        self.assertEqual(updated['title_ja'], '変更後')
        self.client.post(self.url, {'action': 'unpublish'})
        self.assertContains(self.metadata(), 'メタデータ付きの公開済みPDFがありません')

    def test_metadata_excludes_withdrawn_presentations(self):
        self.assign(self.talk)
        missing = Presentation.objects.create(annual_meeting=self.meeting, submission_number='2',
            program_number='ZZ02', title='PDFなし')
        self.assign(missing, 2)
        self.save_pdf(self.talk, self.pdf_bytes())
        Presentation.objects.filter(pk=missing.pk).update(status=Presentation.Status.WITHDRAWN)
        # A withdrawn presentation in another meeting must not affect this meeting.
        Presentation.objects.filter(pk=self.other_talk.pk).update(status=Presentation.Status.WITHDRAWN)
        self.build()
        self.publish()
        self.assertEqual([record['talk_id'] for record in self.metadata().json()['records']],
                         ['FRP001'])
        # Cancellation after publication is applied without rebuilding the PDFs.
        Presentation.objects.filter(pk=self.talk.pk).update(
            status=Presentation.Status.WITHDRAWN, program_number='FRP002')
        self.assertEqual(self.metadata().json()['records'], [])

    def test_metadata_includes_only_available_public_slides(self):
        from django.core.files.base import ContentFile
        from django.test import Client
        import tempfile

        self.assign(self.talk)
        self.save_pdf(self.talk, self.pdf_bytes())
        self.build()
        self.publish()
        with tempfile.TemporaryDirectory() as root, self.settings(SLIDES_ROOT=root):
            self.talk.slides_file.save('slides.pdf', ContentFile(self.pdf_bytes()))
            self.assertIsNone(self.metadata().json()['records'][0]['slides_url'])
            AnnualMeeting.objects.filter(pk=self.meeting.pk).update(slides_published=True)
            record = self.metadata().json()['records'][0]
            self.assertEqual(record['slides_url'], 'http://testserver' + reverse(
                'published_slides_pdf', args=[2027, self.talk.program_number]))
            public = Client().get(record['slides_url'])
            self.assertEqual(public.status_code, 200)
            public.close()
            self.talk.slides_file.storage.delete(self.talk.slides_file.name)
            self.assertIsNone(self.metadata().json()['records'][0]['slides_url'])
            Presentation.objects.filter(pk=self.talk.pk).update(slides_file='')
            self.assertIsNone(self.metadata().json()['records'][0]['slides_url'])

    def test_metadata_publication_time_and_settings_dialog(self):
        from datetime import datetime, timezone
        from unittest.mock import patch
        from .proceedings_publish import publish_proceedings
        self.assign(self.talk)
        self.save_pdf(self.talk, self.pdf_bytes())
        self.build()
        page = self.client.get(self.url)
        self.assertContains(page, 'id="metadata-settings-open"')
        self.assertContains(page, '<dialog class="proceedings-settings" id="metadata-settings"')
        self.assertNotContains(page, 'name="disclosure"')
        with patch('program.proceedings_publish.timezone.now',
                   return_value=datetime(2028, 3, 16, 16, 23, tzinfo=timezone.utc)):
            publish_proceedings(2027)
        self.assertEqual(self.metadata(disclosure='偽の日時').json()['disclosure'],
                         '2028年03月17日 公開')
        self.build()
        self.assertEqual(self.metadata().json()['disclosure'], '2028年03月17日 公開')
        with patch('program.proceedings_publish.timezone.now',
                   return_value=datetime(2028, 4, 1, 0, 5, tzinfo=timezone.utc)):
            publish_proceedings(2027)
        self.assertEqual(self.metadata().json()['disclosure'], '2028年04月01日 公開')
        self.client.post(self.url, {'action': 'unpublish'})
        self.assertContains(self.client.get(self.url), '公開表示: 未公開')
        with patch('program.proceedings_publish.timezone.now',
                   return_value=datetime(2028, 4, 2, 0, 5, tzinfo=timezone.utc)):
            publish_proceedings(2027)
        self.assertEqual(self.metadata().json()['disclosure'], '2028年04月02日 公開')
        invalid = self.metadata(pdfBaseURL='invalid')
        self.assertContains(invalid, 'data-has-errors="true"')

    def test_metadata_permissions_validation_and_legacy_generation(self):
        self.assign(self.talk)
        self.save_pdf(self.talk, self.pdf_bytes())
        self.build()
        self.publish()
        invalid = self.metadata(pdfBaseURL='invalid')
        self.assertEqual(invalid.context['metadata_form'].errors.as_data()['pdfBaseURL'][0].code, 'invalid')
        self.user.user_permissions.remove(Permission.objects.get(
            content_type__app_label='program', codename='change_presentation'))
        self.assertEqual(self.metadata().status_code, 200)
        self.assertEqual(self.metadata().json()['year'], '2027')
        self.assertContains(self.client.post(reverse('procgen', args=[2028]), {
            'action': 'metadata', 'title': 'Other', 'pdfBaseURL': 'https://example.org/PDF'}),
            'メタデータ付きの公開済みPDFがありません')
        from .proceedings_publish import published_directory
        from .proceedings_json import METADATA_FILE
        (published_directory(2027) / METADATA_FILE).unlink()
        self.assertContains(self.metadata(), '加工済みPDFを生成し、公開内容に反映してください')
        self.user.user_permissions.clear()
        self.assertEqual(self.metadata().status_code, 403)
        self.client.logout()
        self.assertEqual(self.metadata().status_code, 302)

    def test_layout_page_sequence_metadata_and_original_preserved(self):
        import pymupdf
        import json
        self.assign(self.talk, 2)
        first = Presentation.objects.create(annual_meeting=self.meeting, submission_number='2',
            program_number='ZZ01', title='First', title_en='English title',
            author_text_en='Alice <sup>1</sup>', status='withdrawn')
        missing = Presentation.objects.create(annual_meeting=self.meeting, submission_number='3',
            program_number='ZZ02', title='Missing')
        self.assign(first, 1)
        self.assign(missing, 3)
        original = self.pdf_bytes(2)
        self.save_pdf(first, original)
        self.save_pdf(self.talk, self.pdf_bytes())
        self.save_pdf(self.other_talk, self.pdf_bytes())
        self.assertRedirects(self.build(), self.url)
        response = self.client.get(reverse('proceedings_download', args=[2027]))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response['Content-Type'], 'application/pdf')
        self.assertIn('proceedings-2027.pdf', response['Content-Disposition'])
        with pymupdf.open(stream=b''.join(response.streaming_content), filetype='pdf') as merged:
            self.assertEqual(merged.page_count, 3)
            self.assertEqual([page.get_label() for page in merged], ['10', '11', '12'])
            self.assertIn('ZZ01', merged[0].get_text())
            self.assertIn('ZZ01', merged[1].get_text())
            self.assertIn('FRP001', merged[2].get_text())
            self.assertIn('- 12 -', merged[2].get_text())
        from program.proceedings_publish import generated_directory
        directory = generated_directory(2027)
        records = json.loads((directory / 'proceedings_list.json').read_text())
        self.assertEqual([(r['talk_id'], r['start_page']) for r in records],
                         [('ZZ01', 10), ('FRP001', 12), ('ZZ02', None)])
        self.assertEqual((directory / 'pdf_page_data.txt').read_text(), '1\tZZ01\t10\n2\tFRP001\t12\n3\tZZ02\t\n')
        with pymupdf.open(directory / 'ZZ01.pdf') as doc:
            self.assertEqual(doc.page_count, 2)
            self.assertEqual(tuple(doc[0].mediabox), (0, 0, 595, 791))
            self.assertEqual(doc.metadata['title'], 'English title')
            self.assertIn('Alice', doc.metadata['author'])
            self.assertEqual(doc[0].get_label(), '10')
            for i in range(2):
                text = doc[i].get_text()
                for expected in ['Original body', 'Proceedings of PASJ', 'September', 'PASJ2027  ZZ01', f'- {10+i} -']:
                    self.assertIn(expected, text)
            self.assertAlmostEqual(doc[0].search_for('PASJ2027  ZZ01')[0].x0, 58, places=1)
            self.assertAlmostEqual(doc[1].search_for('PASJ2027  ZZ01')[0].x1, 537, places=1)
        with first.proceedings_file.open('rb') as saved:
            self.assertEqual(saved.read(), original)
        repeated = self.build()
        self.assertRedirects(repeated, self.url)
        repeated.close()

    def test_invalid_pdf_and_form_return_errors_without_modifying_original(self):
        self.assign(self.talk)
        self.save_pdf(self.talk, b'%PDF-broken')
        with self.assertLogs('program.proceedings', level='WARNING'):
            response = self.build()
        self.assertContains(response, 'FRP001: PDFを加工できません')
        with self.talk.proceedings_file.open('rb') as saved:
            self.assertEqual(saved.read(), b'%PDF-broken')
        for values in [{'start_page': 0}, {'header1': ''}, {'header1': '日本語'}, {'header1': 'W' * 150}]:
            self.assertTrue(self.build(**values).context['build_form'].errors)
        import pymupdf
        with pymupdf.open(stream=self.pdf_bytes(), filetype='pdf') as doc:
            encrypted = doc.tobytes(encryption=pymupdf.PDF_ENCRYPT_AES_256, owner_pw='owner', user_pw='secret')
        self.save_pdf(self.talk, encrypted)
        with self.assertLogs('program.proceedings', level='WARNING'):
            self.assertContains(self.build(), 'PDFを加工できません')

    def test_unassigned_and_permissions(self):
        self.save_pdf(self.talk, self.pdf_bytes())
        self.assertContains(self.build(), '採番・セッション割り当て済みの演題にPDFがありません')
        self.user.user_permissions.remove(Permission.objects.get(
            content_type__app_label='program', codename='change_presentation'))
        self.assertEqual(self.build().status_code, 403)
        self.assertNotContains(self.client.get(self.url), 'id="proceedings-build"')
        self.client.logout()
        self.assertEqual(self.build().status_code, 302)


    def test_build_csrf_and_failure_after_valid_pdf(self):
        from django.test import Client
        csrf_client = Client(enforce_csrf_checks=True)
        csrf_client.force_login(self.user)
        self.assertEqual(csrf_client.post(self.url, {'action': 'build'}).status_code, 403)
        self.assign(self.talk, 1)
        original = self.pdf_bytes()
        self.save_pdf(self.talk, original)
        broken = Presentation.objects.create(annual_meeting=self.meeting, submission_number='2',
            program_number='FRP002', title='Broken')
        self.assign(broken, 2)
        self.save_pdf(broken, b'%PDF-broken')
        with self.assertLogs('program.proceedings', level='WARNING'):
            response = self.build()
        self.assertContains(response, 'FRP002: PDFを加工できません')
        self.assertNotEqual(response['Content-Type'], 'application/zip')
        with self.talk.proceedings_file.open('rb') as saved:
            self.assertEqual(saved.read(), original)

    def test_publication_url_storage_replacement_and_year_isolation(self):
        from django.test import Client
        from pathlib import Path
        self.assign(self.talk)
        self.save_pdf(self.talk, self.pdf_bytes())
        public = Client()
        url = '/2027/web_publish/FRP001.pdf'
        self.assertEqual(public.get(url).status_code, 404)
        response = self.build()
        response.close()
        self.assertEqual(public.get(url).status_code, 404)
        self.assertRedirects(self.publish(), self.url)
        path = Path(self.media.name) / 'published/2027/web_publish/FRP001.pdf'
        first = path.read_bytes()
        response = public.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response['Content-Type'], 'application/pdf')
        self.assertTrue(response['Content-Disposition'].startswith('inline;'))
        self.assertEqual(b''.join(response.streaming_content), first)
        self.assertContains(self.client.get(self.url), url)
        self.assertEqual(public.get('/2028/web_publish/FRP001.pdf').status_code, 404)
        self.assertEqual(public.get('/2099/web_publish/FRP001.pdf').status_code, 404)
        self.assertEqual(public.get('/2027/web_publish/UNKNOWN.pdf').status_code, 404)
        self.assertEqual(public.get('/2027/web_publish/%2e%2e.pdf').status_code, 404)
        self.assertEqual(public.post(url).status_code, 405)
        head = public.head(url)
        self.assertEqual(head.status_code, 200)
        head.close()
        self.save_pdf(self.talk, self.pdf_bytes(2))
        self.build(start_page=20).close()
        self.assertEqual(path.read_bytes(), first)
        self.assertRedirects(self.publish(), self.url)
        self.assertNotEqual(path.read_bytes(), first)
        # Renumbering takes effect on public files after generation and publication.
        Presentation.objects.filter(pk=self.talk.pk).update(program_number='FRP003')
        self.build().close()
        self.assertEqual(public.get(url).status_code, 200)
        self.publish().close()
        self.assertEqual(public.get(url).status_code, 404)
        response = public.get('/2027/web_publish/FRP003.pdf')
        self.assertEqual(response.status_code, 200)
        response.close()

    def test_failed_publication_preserves_previous_generation(self):
        from pathlib import Path
        self.assign(self.talk)
        self.save_pdf(self.talk, self.pdf_bytes())
        self.build().close()
        self.publish().close()
        path = Path(self.media.name) / 'published/2027/web_publish/FRP001.pdf'
        original = path.read_bytes()
        self.save_pdf(self.talk, self.pdf_bytes(2))
        with patch('program.proceedings_publish.os.replace', side_effect=OSError('disk error')):
            with self.assertLogs('program.proceedings', level='WARNING'):
                response = self.build()
        self.assertContains(response, '加工済みPDFを保存できません')
        self.assertEqual(path.read_bytes(), original)
        self.save_pdf(self.talk, b'%PDF-broken')
        with self.assertLogs('program.proceedings', level='WARNING'):
            response = self.build()
        self.assertContains(response, 'PDFを加工できません')
        self.assertEqual(path.read_bytes(), original)


    def test_download_is_separate_and_uses_generated_snapshot(self):
        url = reverse('proceedings_download', args=[2027])
        self.assertEqual(self.client.get(url).status_code, 404)
        self.assign(self.talk)
        self.save_pdf(self.talk, self.pdf_bytes())
        self.assertRedirects(self.build(), self.url)
        self.assertContains(self.client.get(self.url), '結合PDFをダウンロード')
        # Uploaded originals may change without changing the downloadable publication.
        self.save_pdf(self.talk, b'%PDF-broken')
        self.user.user_permissions.remove(Permission.objects.get(
            content_type__app_label='program', codename='change_presentation'))
        with patch('program.views.build_proceedings', side_effect=AssertionError('must not regenerate')):
            response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        import pymupdf
        with pymupdf.open(stream=b''.join(response.streaming_content), filetype='pdf') as merged:
            from program.proceedings_publish import generated_directory
            with pymupdf.open(generated_directory(2027) / 'FRP001.pdf') as source:
                self.assertEqual(merged.page_count, source.page_count)
                self.assertEqual(merged[0].get_text(), source[0].get_text())
        self.assertEqual(self.client.get(reverse('proceedings_download', args=[2028])).status_code, 404)
        self.assertEqual(self.client.post(url).status_code, 405)
        self.user.user_permissions.clear()
        self.assertEqual(self.client.get(url).status_code, 403)
        self.client.logout()
        self.assertEqual(self.client.get(url).status_code, 302)


    def test_publish_requires_generation_permissions_and_csrf(self):
        from django.test import Client
        self.assertContains(self.client.post(self.url, {'action': 'publish'}, follow=True),
                            '先に加工済みPDFを生成してください。')
        csrf_client = Client(enforce_csrf_checks=True)
        csrf_client.force_login(self.user)
        self.assertEqual(csrf_client.post(self.url, {'action': 'publish'}).status_code, 403)
        self.user.user_permissions.remove(Permission.objects.get(
            content_type__app_label='program', codename='change_presentation'))
        self.assertEqual(self.publish().status_code, 403)
        self.assertNotContains(self.client.get(self.url), 'id="proceedings-publish"')
        self.client.logout()
        self.assertEqual(self.publish().status_code, 302)

    def test_publish_uses_generated_snapshot_and_failure_preserves_publication(self):
        from program.proceedings_publish import published_directory
        self.assign(self.talk)
        self.save_pdf(self.talk, self.pdf_bytes())
        self.build().close()
        self.save_pdf(self.talk, b'%PDF-broken')
        with patch('program.views.build_proceedings', side_effect=AssertionError('must not regenerate')):
            self.assertRedirects(self.publish(), self.url)
        path = published_directory(2027) / 'FRP001.pdf'
        original = path.read_bytes()
        self.save_pdf(self.talk, self.pdf_bytes(2))
        self.build().close()
        with patch('program.proceedings_publish.os.replace', side_effect=OSError('disk error')):
            self.assertContains(self.client.post(self.url, {'action': 'publish'}, follow=True),
                                '公開設定を変更できません')
        self.assertEqual(path.read_bytes(), original)
        self.assertRedirects(self.publish(), self.url)
        self.assertNotEqual(path.read_bytes(), original)


    def test_publication_switch_off_and_on_preserves_files(self):
        from django.test import Client
        from program.proceedings_publish import generated_directory
        self.assign(self.talk)
        self.save_pdf(self.talk, self.pdf_bytes())
        self.build().close()
        self.publish().close()
        self.assertContains(self.client.get(self.url), 'aria-checked="true"')
        self.assertRedirects(self.client.post(self.url, {'action': 'unpublish'}), self.url)
        self.assertEqual(Client().get('/2027/web_publish/FRP001.pdf').status_code, 404)
        self.assertTrue((generated_directory(2027) / 'FRP001.pdf').is_file())
        self.assertContains(self.client.get(self.url), 'aria-checked="false"')
        download = self.client.get(reverse('proceedings_download', args=[2027]))
        self.assertEqual(download.status_code, 200)
        download.close()
        self.publish().close()
        response = Client().get('/2027/web_publish/FRP001.pdf')
        self.assertEqual(response.status_code, 200)
        response.close()

    def test_unpublish_permissions_and_csrf(self):
        from django.test import Client
        csrf_client = Client(enforce_csrf_checks=True)
        csrf_client.force_login(self.user)
        self.assertEqual(csrf_client.post(self.url, {'action': 'unpublish'}).status_code, 403)
        self.user.user_permissions.remove(Permission.objects.get(
            content_type__app_label='program', codename='change_presentation'))
        self.assertEqual(self.client.post(self.url, {'action': 'unpublish'}).status_code, 403)


class WorkHistoryTests(TestCase):
    def setUp(self):
        from .models import WorkHistory
        self.history = WorkHistory
        self.user = get_user_model().objects.create_superuser('history-editor', 'history@example.com', 'secret')
        self.client.force_login(self.user)
        self.meeting = AnnualMeeting.objects.create(name='履歴テスト', abbreviation='HISTORY',
            start_date=date(2026, 9, 19), end_date=date(2026, 9, 21), location='東京')
        self.session = Session.objects.create(annual_meeting=self.meeting, name='口頭枠',
            code='HIST', kind=Session.Kind.ORAL, talk_limit=3)
        self.talk = Presentation.objects.create(annual_meeting=self.meeting, submission_number='001',
            title='履歴対象の演題', presentation_format='口頭発表', category_first='加速器')

    def move(self, session_id):
        return self.client.post(reverse('move_presentation'), json.dumps({
            'presentation_id': self.talk.pk, 'session_id': session_id,
            'order': [self.talk.pk], 'meeting_id': self.meeting.pk,
        }), content_type='application/json')

    def test_move_records_actor_assignment_and_automatic_number(self):
        self.assertEqual(self.move(self.session.pk).status_code, 200)
        entry = self.history.objects.get()
        self.assertEqual(entry.actor, self.user)
        self.assertEqual(entry.actor_name, 'history-editor')
        self.assertEqual(entry.annual_meeting, self.meeting)
        self.assertIsNotNone(entry.created_at)
        talk_change = next(change for change in entry.changes if '履歴対象の演題' in change['target'])
        number = next(field for field in talk_change['fields'] if field['label'] == 'プログラム番号')
        self.assertEqual(number['before'], '')
        self.assertEqual(number['after'], 'HIST01')
        response = self.client.get(reverse('work_history', args=[2026]))
        self.assertContains(response, 'history-editor')
        self.assertContains(response, 'HIST01')
        self.assertContains(self.client.get(reverse('organize', args=[2026])), reverse('work_history', args=[2026]))

    def test_invalid_denied_and_unchanged_operations_are_not_recorded(self):
        self.assertEqual(self.move(999999).status_code, 404)
        self.assertFalse(self.history.objects.exists())
        url = reverse('set_timetable_publication', args=[2026])
        self.client.post(url, {'published': 'false'})
        self.client.post(url, {'published': 'invalid'})
        self.assertFalse(self.history.objects.exists())
        reader = get_user_model().objects.create_user('no-permission')
        self.client.force_login(reader)
        self.assertEqual(self.client.post(url, {'published': 'true'}).status_code, 403)
        self.assertEqual(self.client.get(reverse('work_history', args=[2026])).status_code, 403)
        self.assertFalse(self.history.objects.exists())
        self.client.logout()
        self.assertEqual(self.client.get(reverse('work_history', args=[2026])).status_code, 302)

    def test_history_failure_rolls_back_mutation(self):
        with patch('program.history.WorkHistory.objects.create', side_effect=RuntimeError('history unavailable')):
            with self.assertRaises(RuntimeError):
                self.move(self.session.pk)
        self.talk.refresh_from_db()
        self.assertIsNone(self.talk.session_id)
        self.assertIsNone(self.talk.program_number)
        self.assertFalse(self.history.objects.exists())

    def test_history_is_separated_by_meeting_searchable_and_paginated(self):
        other = AnnualMeeting.objects.create(name='別年会', abbreviation='HISTORY2',
            start_date=date(2027, 9, 19), end_date=date(2027, 9, 21), location='東京')
        for i in range(32):
            self.history.objects.create(annual_meeting=self.meeting, actor=self.user,
                actor_name='history-editor', action=f'操作{i}')
        self.history.objects.create(annual_meeting=other, actor=self.user, actor_name='別ユーザー', action='秘密の操作')
        url = reverse('work_history', args=[2026])
        response = self.client.get(url)
        self.assertEqual(len(response.context['page_obj']), 30)
        self.assertNotContains(response, '秘密の操作')
        self.assertEqual(len(self.client.get(url, {'page': 2}).context['page_obj']), 2)
        self.assertEqual(self.client.get(url, {'q': '存在しない'}).context['page_obj'].paginator.count, 0)
        self.assertEqual(self.client.get(url, {'q': '操作31'}).context['page_obj'].paginator.count, 1)
        reader = get_user_model().objects.create_user('history-reader')
        reader.user_permissions.set(Permission.objects.filter(codename__in=['view_presentation', 'view_session']))
        self.client.force_login(reader)
        self.assertEqual(self.client.get(url).status_code, 200)

    def test_actor_name_survives_user_deletion_and_html_is_escaped(self):
        self.client.post(reverse('set_timetable_publication', args=[2026]), {'published': 'true'})
        entry = self.history.objects.get()
        entry.actor_name = '<script>alert(1)</script>'
        entry.save()
        self.user.delete()
        entry.refresh_from_db()
        self.assertIsNone(entry.actor_id)
        reader = get_user_model().objects.create_superuser('replacement', 'r@example.com', 'secret')
        self.client.force_login(reader)
        response = self.client.get(reverse('work_history', args=[2026]))
        self.assertContains(response, '&lt;script&gt;alert(1)&lt;/script&gt;')
        self.assertNotContains(response, '<script>alert(1)</script>')

    def test_excel_import_records_changes_and_rejected_import_has_no_history(self):
        from django.core.files.uploadedfile import SimpleUploadedFile
        self.session.date = self.meeting.start_date
        self.session.start_time = time(9)
        self.session.venue = Venue.objects.create(annual_meeting=self.meeting, name='A会場')
        self.session.save()
        self.move(self.session.pk)
        initial_count = self.history.objects.count()
        workbook = load_workbook(BytesIO(export_program(self.meeting)))
        workbook.active.cell(2, 34).value = 'Excelで変更した題目'
        output = BytesIO()
        workbook.save(output)
        url = reverse('import_program_excel', args=[2026])
        response = self.client.post(url, {'file': SimpleUploadedFile('program.xlsx', output.getvalue())})
        self.assertEqual(response.status_code, 302)
        self.talk.refresh_from_db()
        self.assertEqual(self.talk.title, 'Excelで変更した題目')
        self.assertEqual(self.history.objects.count(), initial_count + 1)
        entry = self.history.objects.first()
        self.assertEqual(entry.action, 'プログラムExcel取り込み')
        self.assertIn('Excelで変更した題目', str(entry.changes))
        workbook.active.cell(2, 10).value = date(2028, 1, 1)
        workbook.active.cell(2, 34).value = '取り込まれない題目'
        output = BytesIO()
        workbook.save(output)
        self.client.post(url, {'file': SimpleUploadedFile('program.xlsx', output.getvalue())})
        self.talk.refresh_from_db()
        self.assertEqual(self.talk.title, 'Excelで変更した題目')
        self.assertEqual(self.history.objects.count(), initial_count + 1)


class SlidesTests(TestCase):
    def setUp(self):
        from tempfile import TemporaryDirectory
        from django.test import override_settings
        self.directory = TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        override = override_settings(SLIDES_ROOT=self.directory.name)
        override.enable()
        self.addCleanup(override.disable)
        self.user = get_user_model().objects.create_user('slides-editor')
        self.user.user_permissions.add(*Permission.objects.filter(
            content_type__app_label='program', codename__in=['view_presentation', 'change_presentation']))
        self.client.force_login(self.user)
        self.meeting = AnnualMeeting.objects.create(name='年会2027', abbreviation='S2027',
            start_date=date(2027, 9, 1), end_date=date(2027, 9, 3))
        self.other = AnnualMeeting.objects.create(name='年会2028', abbreviation='S2028',
            start_date=date(2028, 9, 1), end_date=date(2028, 9, 3))
        self.talk = Presentation.objects.create(annual_meeting=self.meeting,
            submission_number='1', program_number='FROA01', title='スライド対象', status='withdrawn')
        self.other_talk = Presentation.objects.create(annual_meeting=self.other,
            submission_number='1', program_number='FROA01', title='別年会')
        self.url = reverse('slides', args=[2027])
        self.public_url = reverse('published_slides_pdf', args=[2027, 'FROA01'])

    def pdf(self, name='FROA01_oral.pdf', content=b'%PDF-1.4\n%%EOF\n'):
        from django.core.files.uploadedfile import SimpleUploadedFile
        return SimpleUploadedFile(name, content, content_type='application/pdf')

    def test_upload_replace_and_year_isolation(self):
        self.assertContains(self.client.get(reverse('slides_index')), self.url)
        self.assertContains(self.client.get(self.url), '発表取り消し')
        self.assertNotContains(self.client.get(self.url), '別年会')
        self.assertRedirects(self.client.post(self.url, {'file': self.pdf()}), self.url)
        self.talk.refresh_from_db()
        self.other_talk.refresh_from_db()
        self.assertFalse(self.other_talk.slides_file)
        self.assertEqual(self.talk.slides_file.name, '2027/FROA01_oral.pdf')
        self.assertFalse(self.talk.proceedings_file)
        data = b'%PDF-1.4\nreplacement\n%%EOF'
        self.client.post(self.url, {'file': self.pdf(content=data)})
        response = self.client.get(reverse('slides_pdf', args=[2027, 'FROA01']))
        self.assertEqual(b''.join(response.streaming_content), data)
        self.assertEqual(self.client.get(reverse('slides', args=[2029])).status_code, 404)

    def test_validation_rejects_entire_batch(self):
        for name, content in [('FROA01.pdf', b'%PDF-1.4'), ('FROA01_oral.txt', b'%PDF-1.4'),
                              ('UNKNOWN_oral.pdf', b'%PDF-1.4'), ('FROA01_oral.pdf', b'not pdf')]:
            with self.subTest(name=name, content=content):
                response = self.client.post(self.url, {'file': [self.pdf(), self.pdf(name, content)]})
                self.assertEqual(response.status_code, 200)
                self.assertTrue(response.context['form'].errors)
                self.talk.refresh_from_db()
                self.assertFalse(self.talk.slides_file)

    def test_public_url_routes(self):
        from django.urls import resolve
        self.assertEqual(self.public_url, '/2027/web_publish/FROA01_oral.pdf')
        slide = resolve(self.public_url)
        self.assertEqual(slide.url_name, 'published_slides_pdf')
        self.assertEqual(slide.kwargs['program_code'], 'FROA01')
        proceedings = resolve('/2027/web_publish/FROA01.pdf')
        self.assertEqual(proceedings.url_name, 'published_proceedings_pdf')
        self.assertEqual(proceedings.kwargs['program_code'], 'FROA01')

    def test_publication_and_live_replacement(self):
        from django.test import Client
        public = Client()
        self.client.post(self.url, {'file': self.pdf()})
        self.assertEqual(public.get(self.public_url).status_code, 404)
        self.client.post(self.url, {'action': 'publish'})
        response = public.get(self.public_url)
        self.assertEqual(b''.join(response.streaming_content), b'%PDF-1.4\n%%EOF\n')
        data = b'%PDF-1.4\nnew\n%%EOF'
        self.client.post(self.url, {'file': self.pdf(content=data)})
        self.assertEqual(b''.join(public.get(self.public_url).streaming_content), data)
        self.client.post(self.url, {'action': 'unpublish'})
        self.assertEqual(public.get(self.public_url).status_code, 404)
        self.assertEqual(public.get(reverse('slides_pdf', args=[2027, 'FROA01'])).status_code, 302)
        self.assertEqual(public.get(self.url).status_code, 302)

    def test_permissions(self):
        self.user.user_permissions.remove(Permission.objects.get(codename='change_presentation'))
        self.assertNotContains(self.client.get(self.url), 'id="proceedings-upload"')
        for data in ({'action': 'publish'}, {'action': 'unpublish'}, {'file': self.pdf()}):
            self.assertEqual(self.client.post(self.url, data).status_code, 403)
        self.user.user_permissions.clear()
        self.assertEqual(self.client.get(self.url).status_code, 403)

    def test_renumber_keeps_file_and_blocks_collision(self):
        self.client.post(self.url, {'file': self.pdf()})
        Presentation.objects.filter(pk=self.talk.pk).update(program_number='FROA02')
        new_talk = Presentation.objects.create(annual_meeting=self.meeting,
            submission_number='2', program_number='FROA01', title='新しい演題')
        response = self.client.post(self.url, {'file': self.pdf()})
        self.assertTrue(response.context['form'].errors)
        new_talk.refresh_from_db()
        self.assertFalse(new_talk.slides_file)
        self.assertEqual(self.client.get(reverse('slides_pdf', args=[2027, 'FROA02'])).status_code, 200)
        self.assertRedirects(self.client.post(self.url, {'file': self.pdf('FROA02_oral.pdf')}), self.url)
        self.talk.refresh_from_db()
        self.assertEqual(self.talk.slides_file.name, '2027/FROA02_oral.pdf')
