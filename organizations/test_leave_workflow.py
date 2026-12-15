import json
import uuid
from datetime import date
from decimal import Decimal
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from .models import (
    Branch,
    DailyReport,
    Designation,
    Employee,
    Holiday,
    LeaveBalance,
    LeaveEvent,
    LeaveLedgerEntry,
    LeavePolicyAssignment,
    LeaveRequest,
    LeaveType,
    Notification,
    Organization,
    Role,
    User,
    WorkSchedule,
)


@override_settings(PASSWORD_HASHERS=['django.contrib.auth.hashers.MD5PasswordHasher'])
class LeaveWorkflowEndToEndTests(TestCase):
    def setUp(self):
        self.owner = User.objects.create_user(username='owner', first_name='Org', last_name='Owner')
        self.org = Organization.objects.create(owner=self.owner, name='Test Org')
        self.branch_a = Branch.objects.create(organization=self.org, name='Kathmandu', code='ktm')
        self.branch_b = Branch.objects.create(organization=self.org, name='Pokhara', code='pkr')

        self.admin_role = Role.objects.create(organization=self.org, name='Branch Admin', can_manage_users=True)
        self.emp_role = Role.objects.create(organization=self.org, name='Staff', can_manage_users=False)
        self.designation = Designation.objects.create(organization=self.org, name='Associate')

        self.admin_a_user = User.objects.create_user(
            username='admin_a', first_name='Ram', last_name='Manager',
            branch=self.branch_a, role=self.admin_role, is_organization_user=False,
        )
        self.admin_a_emp = Employee.objects.create(
            user=self.admin_a_user, employee_code='EMP-001', department='Operations',
            designation=self.designation, joined_on=date(2024, 1, 1), daily_report_required=True,
        )

        self.emp_a_user = User.objects.create_user(
            username='emp_a', first_name='Sita', last_name='Staff',
            branch=self.branch_a, role=self.emp_role, is_organization_user=False,
        )
        self.emp_a = Employee.objects.create(
            user=self.emp_a_user, employee_code='EMP-002', department='Sales',
            designation=self.designation, joined_on=date(2024, 1, 1), daily_report_required=True,
        )

        self.emp_b_user = User.objects.create_user(
            username='emp_b', first_name='Hari', last_name='BranchB',
            branch=self.branch_b, role=self.admin_role, is_organization_user=False,
        )
        self.emp_b = Employee.objects.create(
            user=self.emp_b_user, employee_code='EMP-003', department='Sales',
            designation=self.designation, joined_on=date(2024, 1, 1), daily_report_required=True,
        )

        self.foreign_owner = User.objects.create_user(username='foreign_owner')
        self.foreign_org = Organization.objects.create(owner=self.foreign_owner, name='Foreign Org')

        WorkSchedule.objects.create(organization=self.org, branch=None, weekly_off_days=['sat'], updated_by=self.owner)
        Holiday.objects.create(organization=self.org, branch=None, date=date(2026, 12, 14), name='Org Monday Holiday', is_active=True, created_by=self.owner)
        Holiday.objects.create(organization=self.org, branch=self.branch_a, date=date(2026, 12, 15), name='KTM Tuesday Holiday', is_active=True, created_by=self.owner)
        Holiday.objects.create(organization=self.org, branch=None, date=date(2026, 12, 16), name='Inactive Holiday', is_active=False, created_by=self.owner)

        self.annual_leave = LeaveType.objects.create(
            organization=self.org,
            name='Annual Leave',
            code='AL',
            is_paid=True,
            allocation_mode='opening',
            annual_quota=Decimal('18.00'),
            allow_half_day=True,
            count_intervening_non_working_days=False,
            created_by=self.owner,
            updated_by=self.owner,
        )
        self.medical_leave = LeaveType.objects.create(
            organization=self.org,
            name='Medical Leave',
            code='ML',
            is_paid=True,
            allocation_mode='opening',
            annual_quota=Decimal('10.00'),
            requires_attachment=True,
            allow_half_day=False,
            count_intervening_non_working_days=True,
            created_by=self.owner,
            updated_by=self.owner,
        )

        # Initialize balances via Phase C allocate endpoint
        self.client.force_login(self.owner)
        res = self.req('post', 'leave/balances/allocate', {'mode': 'opening', 'leave_year': 2026})
        self.assertEqual(res.status_code, 200)

    def req(self, method, path, data=None):
        url = f'/api/workspace/{path}/'
        if method == 'get':
            return self.client.get(url, data or {})
        return getattr(self.client, method)(
            url,
            json.dumps(data if data is not None else {}),
            content_type='application/json',
        )

    def test_scenarios_1_to_8_submission_calculation_overlap_attachments_and_isolation(self):
        self.client.force_login(self.emp_a_user)

        # Scenarios 1, 3, 4, 5: Multi-day submission excluding Sat weekly off & Mon/Tue active holidays (Dec 12 Sat .. Dec 17 Thu)
        # Sat 12 (off), Sun 13 (work), Mon 14 (Org hol), Tue 15 (KTM hol), Wed 16 (inactive hol -> work), Thu 17 (work) => 3.00 days
        req_id = str(uuid.uuid4())
        sub = self.req('post', 'leave/requests', {
            'leave_type_id': self.annual_leave.pk,
            'start_date': '2026-12-12',
            'end_date': '2026-12-17',
            'duration_type': 'full_day',
            'reason': 'Family travel',
            'request_id': req_id,
        })
        self.assertEqual(sub.status_code, 201, sub.content)
        data = sub.json()
        self.assertEqual(data['calculated_days'], '3.00')
        self.assertEqual(data['excluded_holidays_count'], 2)
        self.assertEqual(data['excluded_weekly_offs_count'], 1)
        self.assertEqual(data['status'], 'pending')

        # Idempotent retry with same request_id returns 200 without duplicating pending hold
        dup_idemp = self.req('post', 'leave/requests', {
            'leave_type_id': self.annual_leave.pk,
            'start_date': '2026-12-12',
            'end_date': '2026-12-17',
            'duration_type': 'full_day',
            'reason': 'Family travel',
            'request_id': req_id,
        })
        self.assertEqual(dup_idemp.status_code, 200)
        self.assertEqual(dup_idemp.json()['id'], data['id'])

        # Scenario 13: Pending held separately from used
        bal = LeaveBalance.objects.get(employee=self.emp_a, leave_type=self.annual_leave, leave_year=2026)
        self.assertEqual(bal.pending, Decimal('3.00'))
        self.assertEqual(bal.used, Decimal('0.00'))
        self.assertEqual(bal.available_balance, Decimal('15.00'))

        # Notification emitted to approvers (supervisors / owner) on submit
        self.assertTrue(Notification.objects.filter(kind='leave_submitted', url='/leave/approvals').exists())

        # Scenario 7: Overlapping request blocked
        overlap = self.req('post', 'leave/requests', {
            'leave_type_id': self.annual_leave.pk,
            'start_date': '2026-12-16',
            'end_date': '2026-12-18',
            'duration_type': 'full_day',
            'reason': 'Overlapping dates',
        })
        self.assertEqual(overlap.status_code, 400)

        # Scenario 2: Half-day morning & afternoon on SAME date allowed, second morning blocked
        am = self.req('post', 'leave/requests', {
            'leave_type_id': self.annual_leave.pk,
            'start_date': '2026-12-20',
            'end_date': '2026-12-20',
            'duration_type': 'half_day',
            'half_day_session': 'morning',
            'reason': 'Morning errand',
        })
        self.assertEqual(am.status_code, 201, am.content)
        self.assertEqual(am.json()['calculated_days'], '0.50')

        am_dup = self.req('post', 'leave/requests', {
            'leave_type_id': self.annual_leave.pk,
            'start_date': '2026-12-20',
            'end_date': '2026-12-20',
            'duration_type': 'half_day',
            'half_day_session': 'morning',
            'reason': 'Duplicate morning',
        })
        self.assertEqual(am_dup.status_code, 400)

        pm = self.req('post', 'leave/requests', {
            'leave_type_id': self.annual_leave.pk,
            'start_date': '2026-12-20',
            'end_date': '2026-12-20',
            'duration_type': 'half_day',
            'half_day_session': 'afternoon',
            'reason': 'Afternoon clinic',
        })
        self.assertEqual(pm.status_code, 201, pm.content)

        # Scenario 6 & Attachment requirement: Medical leave counts intervening holidays & requires file upload
        no_att = self.req('post', 'leave/requests', {
            'leave_type_id': self.medical_leave.pk,
            'start_date': '2026-12-21',
            'end_date': '2026-12-22',
            'duration_type': 'full_day',
            'reason': 'Doctor rest',
        })
        self.assertEqual(no_att.status_code, 400)

        # Multipart submission with attachment on Fri Dec 18..Sun Dec 20 for another employee (emp_b) -> let's test Dec 24..27 (Thu work, Fri work, Sat off intervening, Sun work -> 4.00 days!)
        pdf = SimpleUploadedFile('doctor.pdf', b'%PDF-1.4\n%test\n', content_type='application/pdf')
        with_att = self.client.post(
            '/api/workspace/leave/requests/',
            {
                'leave_type_id': str(self.medical_leave.pk),
                'start_date': '2026-12-24',
                'end_date': '2026-12-27',
                'duration_type': 'full_day',
                'reason': 'Recovery with intervening Saturday rule',
                'attachments': pdf,
            },
        )
        self.assertEqual(with_att.status_code, 201, with_att.content)
        att_data = with_att.json()
        self.assertEqual(att_data['calculated_days'], '4.00')
        self.assertEqual(len(att_data['attachments']), 1)

        # Protected attachment download works for requester and blocks unrelated employee
        att_id = att_data['attachments'][0]['id']
        dl_own = self.client.get(f'/api/workspace/leave/attachments/{att_id}/download/')
        self.assertEqual(dl_own.status_code, 200)
        dl_own.close()

        # Scenario 8: Employee isolation (emp_b cannot view/edit/download emp_a's leave)
        self.client.force_login(self.emp_b_user)
        self.assertEqual(self.req('get', f'leave/requests/{data["id"]}').status_code, 403)
        self.assertEqual(self.req('get', 'leave/requests', {'employee': self.emp_a.pk}).status_code, 403)
        self.assertEqual(self.req('patch', f'leave/requests/{data["id"]}', {'reason': 'Hack'}).status_code, 403)
        self.assertEqual(self.client.get(f'/api/workspace/leave/attachments/{att_id}/download/').status_code, 403)

    def test_scenarios_9_to_18_approvals_returns_cancellations_self_approval_and_snapshots(self):
        # Configure Branch A assignment with admin_a as primary and emp_b as alternative
        LeavePolicyAssignment.objects.create(
            organization=self.org,
            branch=self.branch_a,
            primary_approver=self.admin_a_user,
            alternative_approver=self.emp_b_user,
            created_by=self.owner,
            updated_by=self.owner,
        )

        # Scenario 12: Branch Admin A submits own leave -> self-approval excluded, routed to emp_b_user!
        self.client.force_login(self.admin_a_user)
        own_sub = self.req('post', 'leave/requests', {
            'leave_type_id': self.annual_leave.pk,
            'start_date': '2026-12-21',
            'end_date': '2026-12-22',
            'duration_type': 'full_day',
            'reason': 'Personal work',
        })
        self.assertEqual(own_sub.status_code, 201, own_sub.content)
        own_data = own_sub.json()
        self.assertEqual(own_data['assigned_approver']['id'], self.emp_b_user.pk)

        # Even if admin_a tries to call approve/delegate on their own request, backend strictly blocks with 403!
        self_app = self.req('post', f'leave/requests/{own_data["id"]}/action', {'action': 'approve', 'version': own_data['version']})
        self.assertEqual(self_app.status_code, 403)
        self_del = self.req('post', f'leave/requests/{own_data["id"]}/action', {'action': 'delegate', 'delegated_approver_id': self.owner.pk, 'version': own_data['version']})
        self.assertEqual(self_del.status_code, 403)

        # Employee emp_a submits request
        self.client.force_login(self.emp_a_user)
        r1 = self.req('post', 'leave/requests', {
            'leave_type_id': self.annual_leave.pk,
            'start_date': '2026-12-21',
            'end_date': '2026-12-22',
            'duration_type': 'full_day',
            'reason': 'Trip',
        }).json()

        # Scenario 11: Manager returns for correction (requires reason), releases pending, employee edits & resubmits
        self.client.force_login(self.admin_a_user)
        ret_no_reason = self.req('post', f'leave/requests/{r1["id"]}/action', {'action': 'return', 'version': r1['version'], 'reason': ''})
        self.assertEqual(ret_no_reason.status_code, 400)

        ret = self.req('post', f'leave/requests/{r1["id"]}/action', {
            'action': 'return',
            'version': r1['version'],
            'reason': 'Please clarify dates to single day',
        })
        self.assertEqual(ret.status_code, 200)
        self.assertEqual(ret.json()['status'], 'returned')
        bal = LeaveBalance.objects.get(employee=self.emp_a, leave_type=self.annual_leave, leave_year=2026)
        self.assertEqual(bal.pending, Decimal('0.00'))

        self.client.force_login(self.emp_a_user)
        resub = self.req('patch', f'leave/requests/{r1["id"]}', {
            'start_date': '2026-12-21',
            'end_date': '2026-12-21',
            'duration_type': 'full_day',
            'reason': 'Updated to single day',
            'version': ret.json()['version'],
        })
        self.assertEqual(resub.status_code, 200)
        self.assertEqual(resub.json()['status'], 'pending')
        self.assertEqual(resub.json()['calculated_days'], '1.00')
        bal.refresh_from_db()
        self.assertEqual(bal.pending, Decimal('1.00'))

        # Delegate approval to owner and approve (Scenario 9 & 14)
        self.client.force_login(self.admin_a_user)
        delegated = self.req('post', f'leave/requests/{r1["id"]}/action', {
            'action': 'delegate',
            'delegated_approver_id': self.owner.pk,
            'version': resub.json()['version'],
            'reason': 'OOTO',
        })
        self.assertEqual(delegated.status_code, 200)

        self.client.force_login(self.owner)
        approved = self.req('post', f'leave/requests/{r1["id"]}/action', {
            'action': 'approve',
            'version': delegated.json()['version'],
            'reason': 'Enjoy your day off',
        })
        self.assertEqual(approved.status_code, 200)
        self.assertEqual(approved.json()['status'], 'approved')

        bal.refresh_from_db()
        self.assertEqual(bal.pending, Decimal('0.00'))
        self.assertEqual(bal.used, Decimal('1.00'))
        self.assertEqual(bal.available_balance, Decimal('17.00'))
        self.assertTrue(
            LeaveLedgerEntry.objects.filter(
                employee=self.emp_a, leave_type=self.annual_leave, transaction_type='approved_usage', amount=Decimal('-1.00')
            ).exists()
        )

        # Scenario 18: Policy edit (making 2026-12-21 a holiday!) does NOT rewrite old approved snapshot or calculation!
        Holiday.objects.create(organization=self.org, branch=None, date=date(2026, 12, 21), name='Late Holiday', is_active=True, created_by=self.owner)
        req_obj = LeaveRequest.objects.get(pk=r1['id'])
        self.assertEqual(req_obj.calculated_days, Decimal('1.00'))
        self.assertEqual(req_obj.policy_snapshot['charged_days'], '1.00')

        # Scenario 15: Cancellation request + approve_cancel reverses exact snapshot amount (1.00) via cancellation_reversal ledger entry
        self.client.force_login(self.emp_a_user)
        req_cancel = self.req('post', f'leave/requests/{r1["id"]}/action', {
            'action': 'request_cancel',
            'version': approved.json()['version'],
            'reason': 'Plans changed',
        })
        self.assertEqual(req_cancel.status_code, 200)
        self.assertEqual(req_cancel.json()['status'], 'cancellation_requested')

        self.client.force_login(self.owner)
        app_cancel = self.req('post', f'leave/requests/{r1["id"]}/action', {
            'action': 'approve_cancel',
            'version': req_cancel.json()['version'],
            'reason': 'Cancellation approved',
        })
        self.assertEqual(app_cancel.status_code, 200)
        self.assertEqual(app_cancel.json()['status'], 'cancelled')

        bal.refresh_from_db()
        self.assertEqual(bal.used, Decimal('0.00'))
        self.assertEqual(bal.available_balance, Decimal('18.00'))
        self.assertTrue(
            LeaveLedgerEntry.objects.filter(
                employee=self.emp_a, leave_type=self.annual_leave, transaction_type='cancellation_reversal', amount=Decimal('1.00')
            ).exists()
        )

        # Scenario 10: Rejection requires reason & releases pending
        self.client.force_login(self.emp_a_user)
        r2 = self.req('post', 'leave/requests', {
            'leave_type_id': self.annual_leave.pk,
            'start_date': '2026-12-22',
            'end_date': '2026-12-22',
            'duration_type': 'full_day',
            'reason': 'One day off',
        }).json()

        self.client.force_login(self.admin_a_user)
        self.assertEqual(self.req('post', f'leave/requests/{r2["id"]}/action', {'action': 'reject', 'version': r2['version'], 'reason': ' '}).status_code, 400)
        rej = self.req('post', f'leave/requests/{r2["id"]}/action', {'action': 'reject', 'version': r2['version'], 'reason': 'Peak sales day'})
        self.assertEqual(rej.status_code, 200)
        self.assertEqual(rej.json()['status'], 'rejected')
        bal.refresh_from_db()
        self.assertEqual(bal.pending, Decimal('0.00'))

        # LeaveEvent immutability
        ev = LeaveEvent.objects.first()
        with self.assertRaises(ValidationError):
            ev.delete()

        # Scenarios 16 & 17: HR manual adjustment & HR historical entry also succeed cleanly on same employee
        self.client.force_login(self.owner)
        self.assertEqual(self.req('post', 'leave/balances/adjust', {
            'employee_id': self.emp_a.pk, 'leave_type_id': self.annual_leave.pk, 'leave_year': 2026,
            'amount': '1.00', 'reason': 'HR bonus leave',
        }).status_code, 200)
        self.assertEqual(self.req('post', 'leave/historical', {
            'employee_id': self.emp_a.pk, 'leave_type_id': self.annual_leave.pk,
            'start_date': '2026-12-06', 'end_date': '2026-12-06', 'duration_type': 'full', 'reason': 'Prior leave',
        }).status_code, 201)

    def test_scenarios_19_and_20_dashboard_missing_reports_calendar_and_exports(self):
        # Submit and approve a full-day leave covering Dec 23, 2026 (working Wednesday) for emp_a
        self.client.force_login(self.emp_a_user)
        sub = self.req('post', 'leave/requests', {
            'leave_type_id': self.annual_leave.pk,
            'start_date': '2026-12-23',
            'end_date': '2026-12-23',
            'duration_type': 'full_day',
            'reason': 'Approved day off',
        }).json()

        # Submit another pending leave for summary & dashboard pending count
        self.req('post', 'leave/requests', {
            'leave_type_id': self.annual_leave.pk,
            'start_date': '2026-12-24',
            'end_date': '2026-12-24',
            'duration_type': 'full_day',
            'reason': 'Pending day off',
        })

        self.client.force_login(self.owner)
        self.req('post', f'leave/requests/{sub["id"]}/action', {'action': 'approve', 'version': sub['version']})

        # Missing reports on 2026-12-23 excludes emp_a (approved full-day leave) while retaining admin_a_emp & emp_b
        missing_res = self.req('get', 'reports/missing', {'date': '2026-12-23'})
        self.assertEqual(missing_res.status_code, 200)
        missing_names = {row['employee_name'] for row in missing_res.json()['results']}
        self.assertNotIn('Sita Staff', missing_names)
        self.assertIn('Ram Manager', missing_names)

        # Team calendar kind='leave' returns leaves + holidays + weekly_off_days
        cal_res = self.req('get', 'calendar/events', {'kind': 'leave', 'from': '2026-12-01', 'to': '2026-12-31'})
        self.assertEqual(cal_res.status_code, 200)
        cal_payload = cal_res.json()
        self.assertEqual(len(cal_payload['results']), 2)
        self.assertEqual(cal_payload['weekly_off_days'], ['sat'])
        self.assertTrue(any(h['date'] == '2026-12-14' for h in cal_payload['holidays']))

        # Dashboard operations counts match live DB pending leaves
        dash_res = self.req('get', 'dashboard', {'section': 'operations', 'from': '2026-12-01', 'to': '2026-12-31'})
        self.assertEqual(dash_res.status_code, 200)
        counts = dash_res.json()['counts']
        self.assertEqual(counts['Pending leave approvals'], 1)
        self.assertIn('On leave today', counts)

        # Leave summary & exports (CSV/XLSX/Print) + core SMS modules unaffected
        summary_res = self.req('get', 'leave/summary')
        self.assertEqual(summary_res.status_code, 200)
        self.assertEqual(summary_res.json()['approvals_pending'], 1)
        self.assertEqual(self.req('get', 'leave/requests/export', {'format': 'csv'}).status_code, 200)
        self.assertEqual(self.req('get', 'branches').status_code, 200)
        self.assertEqual(self.req('get', 'employees').status_code, 200)

    def test_payroll_finalization_lock_and_correction(self):
        self.client.force_login(self.emp_a_user)
        sub = self.req('post', 'leave/requests', {
            'leave_type_id': self.annual_leave.pk,
            'start_date': '2026-12-23',
            'end_date': '2026-12-23',
            'duration_type': 'full_day',
            'reason': 'December break',
        }).json()

        self.client.force_login(self.owner)
        app = self.req('post', f'leave/requests/{sub["id"]}/action', {'action': 'approve', 'version': sub['version']}).json()

        # Non-manager employee cannot finalize payroll
        self.client.force_login(self.emp_a_user)
        self.assertEqual(
            self.req('post', f'leave/requests/{sub["id"]}/payroll-lock', {'action': 'mark_payroll_finalized'}).status_code,
            403,
        )

        # HR/Owner marks approved leave as payroll finalized
        self.client.force_login(self.owner)
        locked = self.req('post', f'leave/requests/{sub["id"]}/payroll-lock', {
            'action': 'mark_payroll_finalized',
            'version': app['version'],
            'reason': 'Dec 2026 payroll finalized',
        })
        self.assertEqual(locked.status_code, 200, locked.content)
        locked_data = locked.json()
        self.assertTrue(locked_data['is_payroll_finalized'])
        self.assertIn('payroll_correction', locked_data['available_actions'])
        self.assertNotIn('approve_cancel', locked_data['available_actions'])

        # Normal employee cancellation is strictly blocked once finalized
        self.client.force_login(self.emp_a_user)
        blocked_cancel = self.req('post', f'leave/requests/{sub["id"]}/action', {
            'action': 'request_cancel',
            'version': locked_data['version'],
            'reason': 'Want to cancel after payroll',
        })
        self.assertEqual(blocked_cancel.status_code, 400)
        self.assertIn('finalized payroll period', blocked_cancel.json()['error'])

        # Manager approve_cancel is also strictly blocked even if status were cancellation_requested
        LeaveRequest.objects.filter(pk=sub['id']).update(status='cancellation_requested')
        locked_data_ver = locked_data['version']
        self.client.force_login(self.owner)
        blocked_mgr_cancel = self.req('post', f'leave/requests/{sub["id"]}/action', {
            'action': 'approve_cancel',
            'version': locked_data_ver,
            'reason': 'Attempted bypass',
        })
        self.assertEqual(blocked_mgr_cancel.status_code, 400)
        self.assertIn('finalized payroll period', blocked_mgr_cancel.json()['error'])
        LeaveRequest.objects.filter(pk=sub['id']).update(status='approved')

        # Payroll correction requires reason and writes immutable LeaveEvent + LeaveLedgerEntry adjustment
        no_reason = self.req('post', f'leave/requests/{sub["id"]}/payroll-lock', {
            'action': 'payroll_correction',
            'version': locked_data_ver,
            'reason': ' ',
        })
        self.assertEqual(no_reason.status_code, 400)

        corr = self.req('post', f'leave/requests/{sub["id"]}/payroll-lock', {
            'action': 'payroll_correction',
            'version': locked_data_ver,
            'adjustment_amount': '1.00',
            'reason': 'Credit 1 day in Jan 2027 cycle',
        })
        self.assertEqual(corr.status_code, 200, corr.content)
        self.assertEqual(corr.json()['calculated_days'], '1.00')
        self.assertTrue(
            LeaveEvent.objects.filter(leave_request_id=sub['id'], action='payroll_correction').exists()
        )
        self.assertTrue(
            LeaveLedgerEntry.objects.filter(
                employee=self.emp_a,
                leave_type=self.annual_leave,
                reference_code=f'PAYROLL-CORR-{sub["id"]}',
                amount=Decimal('1.00'),
            ).exists()
        )

    def test_leave_history_multi_filter_and_permission_boundaries(self):
        # Create two requests across branches & statuses
        self.client.force_login(self.emp_a_user)
        r_a = self.req('post', 'leave/requests', {
            'leave_type_id': self.annual_leave.pk,
            'start_date': '2026-12-23',
            'end_date': '2026-12-23',
            'duration_type': 'full_day',
            'reason': 'KTM sales leave',
        }).json()

        self.client.force_login(self.emp_b_user)
        r_b = self.req('post', 'leave/requests', {
            'leave_type_id': self.annual_leave.pk,
            'start_date': '2026-12-24',
            'end_date': '2026-12-24',
            'duration_type': 'full_day',
            'reason': 'PKR branch leave',
        }).json()

        self.client.force_login(self.owner)
        app_a = self.req('post', f'leave/requests/{r_a["id"]}/action', {'action': 'approve', 'version': r_a['version']}).json()
        self.req('post', f'leave/requests/{r_a["id"]}/payroll-lock', {'action': 'mark_payroll_finalized', 'version': app_a['version']})
        self.req('post', f'leave/requests/{r_b["id"]}/action', {'action': 'reject', 'version': r_b['version'], 'reason': 'Busy'})

        # Owner filters by department, branch, status, payroll lock, date range
        f1 = self.req('get', 'leave/requests', {
            'branch': self.branch_a.pk,
            'department': 'Sales',
            'leave_type': self.annual_leave.pk,
            'status': 'approved',
            'is_payroll_finalized': 'true',
            'date_from': '2026-12-20',
            'date_to': '2026-12-23',
            'search': 'KTM',
        })
        self.assertEqual(f1.status_code, 200)
        self.assertEqual([row['id'] for row in f1.json()['results']], [r_a['id']])

        f_rr = self.req('get', 'leave/requests', {'status': 'returned_or_rejected'})
        self.assertEqual(f_rr.status_code, 200)
        self.assertEqual([row['id'] for row in f_rr.json()['results']], [r_b['id']])

        # Export respects filters
        exp = self.req('get', 'leave/requests/export', {'format': 'csv', 'is_payroll_finalized': 'true'})
        self.assertEqual(exp.status_code, 200)
        self.assertIn(b'Sita Staff', exp.content)

        # Branch Admin A only sees Branch A & gets 403 filtering Branch B
        self.client.force_login(self.admin_a_user)
        a_list = self.req('get', 'leave/requests')
        self.assertEqual({row['id'] for row in a_list.json()['results']}, {r_a['id']})
        self.assertEqual(self.req('get', 'leave/requests', {'branch': self.branch_b.pk}).status_code, 403)

        # Employee A sees only own requests & gets 403 filtering Branch B or Emp B
        self.client.force_login(self.emp_a_user)
        self.assertEqual({row['id'] for row in self.req('get', 'leave/requests').json()['results']}, {r_a['id']})
        self.assertEqual(self.req('get', 'leave/requests', {'employee': self.emp_b.pk}).status_code, 403)
        self.assertEqual(self.req('get', 'leave/requests', {'branch': self.branch_b.pk}).status_code, 403)
