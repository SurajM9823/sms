import json
from datetime import date
from decimal import Decimal
from django.core.exceptions import ValidationError
from django.test import TestCase, override_settings
from .leave_ledger import get_or_create_balance
from .models import (
    Branch,
    Designation,
    Employee,
    Holiday,
    LeaveBalance,
    LeaveLedgerEntry,
    LeavePolicyAssignment,
    LeaveType,
    Organization,
    Role,
    User,
    WorkSchedule,
)


@override_settings(PASSWORD_HASHERS=['django.contrib.auth.hashers.MD5PasswordHasher'])
class LeaveBalanceAndLedgerTests(TestCase):
    def setUp(self):
        self.owner = User.objects.create_user(username='owner', first_name='Org', last_name='Owner')
        self.org = Organization.objects.create(owner=self.owner, name='Test Org')
        self.branch_a = Branch.objects.create(organization=self.org, name='Kathmandu', code='ktm')
        self.branch_b = Branch.objects.create(organization=self.org, name='Pokhara', code='pkr')

        self.admin_role = Role.objects.create(organization=self.org, name='Branch Admin', can_manage_users=True)
        self.emp_role = Role.objects.create(organization=self.org, name='Staff', can_manage_users=False)
        self.designation = Designation.objects.create(organization=self.org, name='Associate')

        self.admin_a_user = User.objects.create_user(
            username='admin_a', first_name='Admin', last_name='A',
            branch=self.branch_a, role=self.admin_role, is_organization_user=False,
        )
        self.admin_a_emp = Employee.objects.create(
            user=self.admin_a_user, employee_code='EMP-001', department='Operations',
            designation=self.designation, joined_on=date(2024, 1, 1),
        )

        self.emp_a_user = User.objects.create_user(
            username='emp_a', first_name='Sita', last_name='Staff',
            branch=self.branch_a, role=self.emp_role, is_organization_user=False,
        )
        self.emp_a = Employee.objects.create(
            user=self.emp_a_user, employee_code='EMP-002', department='Sales',
            designation=self.designation, joined_on=date(2026, 7, 1),
        )

        self.emp_b_user = User.objects.create_user(
            username='emp_b', first_name='Hari', last_name='Pokhara',
            branch=self.branch_b, role=self.emp_role, is_organization_user=False,
        )
        self.emp_b = Employee.objects.create(
            user=self.emp_b_user, employee_code='EMP-003', department='Sales',
            designation=self.designation, joined_on=date(2025, 1, 1),
        )

        self.foreign_owner = User.objects.create_user(username='foreign_owner')
        self.foreign_org = Organization.objects.create(owner=self.foreign_owner, name='Foreign Org')
        self.foreign_branch = Branch.objects.create(organization=self.foreign_org, name='Other', code='oth')
        self.foreign_desig = Designation.objects.create(organization=self.foreign_org, name='Staff')
        self.foreign_emp_user = User.objects.create_user(
            username='foreign_emp', first_name='Foreign', last_name='User',
            branch=self.foreign_branch, is_organization_user=False,
        )
        self.foreign_emp = Employee.objects.create(
            user=self.foreign_emp_user, designation=self.foreign_desig, joined_on=date(2025, 1, 1),
        )

        WorkSchedule.objects.create(organization=self.org, branch=None, weekly_off_days=['sat'], updated_by=self.owner)
        Holiday.objects.create(organization=self.org, branch=None, date=date(2026, 12, 14), name='Org Holiday', is_active=True, created_by=self.owner)
        Holiday.objects.create(organization=self.org, branch=self.branch_a, date=date(2026, 12, 15), name='KTM Holiday', is_active=True, created_by=self.owner)
        Holiday.objects.create(organization=self.org, branch=None, date=date(2026, 12, 16), name='Inactive Holiday', is_active=False, created_by=self.owner)

        self.annual_leave = LeaveType.objects.create(
            organization=self.org,
            name='Annual Leave',
            code='AL',
            is_paid=True,
            allocation_mode='opening',
            annual_quota=Decimal('18.00'),
            prorate_on_join=True,
            allow_negative_balance=True,
            max_negative_balance=Decimal('2.00'),
            allow_half_day=True,
            created_by=self.owner,
            updated_by=self.owner,
        )
        self.sick_leave = LeaveType.objects.create(
            organization=self.org,
            name='Sick Leave',
            code='SL',
            is_paid=True,
            allocation_mode='monthly_accrual',
            annual_quota=Decimal('12.00'),
            monthly_accrual_rate=Decimal('1.00'),
            allow_negative_balance=False,
            max_negative_balance=Decimal('0.00'),
            allow_half_day=True,
            created_by=self.owner,
            updated_by=self.owner,
        )

        self.client.force_login(self.owner)

    def req(self, method, path, data=None):
        url = f'/api/workspace/{path}/'
        if method == 'get':
            return self.client.get(url, data or {})
        return getattr(self.client, method)(
            url,
            json.dumps(data if data is not None else {}),
            content_type='application/json',
        )

    def test_balance_initialization_opening_and_idempotent_monthly_accrual(self):
        bal, policy = get_or_create_balance(self.admin_a_emp, self.annual_leave, 2026)
        self.assertEqual(bal.available_balance, Decimal('0.00'))
        self.assertEqual(policy['leave_type_code'], 'AL')

        # Opening allocation across active employees
        res = self.req('post', 'leave/balances/allocate', {
            'mode': 'opening',
            'leave_year': 2026,
        })
        self.assertEqual(res.status_code, 200, res.content)
        payload = res.json()
        self.assertEqual(payload['credited_count'], 3)
        self.assertEqual(payload['skipped_count'], 0)

        bal_admin = LeaveBalance.objects.get(employee=self.admin_a_emp, leave_type=self.annual_leave, leave_year=2026)
        self.assertEqual(bal_admin.opening_balance, Decimal('18.00'))
        self.assertEqual(bal_admin.available_balance, Decimal('18.00'))

        # Mid-year joiner emp_a (2026-07-01): 184/365 * 18.00 = 9.07
        bal_emp_a = LeaveBalance.objects.get(employee=self.emp_a, leave_type=self.annual_leave, leave_year=2026)
        self.assertEqual(bal_emp_a.opening_balance, Decimal('9.07'))

        # Re-running opening allocation is idempotent (no double-credit)
        res2 = self.req('post', 'leave/balances/allocate', {
            'mode': 'opening',
            'leave_year': 2026,
        })
        self.assertEqual(res2.status_code, 200)
        self.assertEqual(res2.json()['credited_count'], 0)
        self.assertEqual(res2.json()['skipped_count'], 3)
        bal_admin.refresh_from_db()
        self.assertEqual(bal_admin.opening_balance, Decimal('18.00'))

        # Monthly accrual for Dec 2026
        acc_res = self.req('post', 'leave/balances/allocate', {
            'mode': 'monthly_accrual',
            'leave_year': 2026,
            'month': 12,
        })
        self.assertEqual(acc_res.status_code, 200, acc_res.content)
        self.assertEqual(acc_res.json()['credited_count'], 3)

        sick_emp_a = LeaveBalance.objects.get(employee=self.emp_a, leave_type=self.sick_leave, leave_year=2026)
        self.assertEqual(sick_emp_a.accrued, Decimal('1.00'))

        # Re-running same month accrual skips cleanly
        acc_res2 = self.req('post', 'leave/balances/allocate', {
            'mode': 'monthly_accrual',
            'leave_year': 2026,
            'month': 12,
        })
        self.assertEqual(acc_res2.status_code, 200)
        self.assertEqual(acc_res2.json()['credited_count'], 0)
        self.assertEqual(acc_res2.json()['skipped_count'], 3)

    def test_manual_adjustments_negative_limits_and_immutable_ledger(self):
        # Missing reason rejected
        bad = self.req('post', 'leave/balances/adjust', {
            'employee_id': self.emp_a.pk,
            'leave_type_id': self.sick_leave.pk,
            'leave_year': 2026,
            'amount': '2.00',
            'reason': '   ',
        })
        self.assertEqual(bad.status_code, 400)

        # Positive adjustment
        pos = self.req('post', 'leave/balances/adjust', {
            'employee_id': self.emp_a.pk,
            'leave_type_id': self.sick_leave.pk,
            'leave_year': 2026,
            'amount': '2.00',
            'reason': 'Compensatory weekend work credit',
        })
        self.assertEqual(pos.status_code, 200, pos.content)
        self.assertEqual(pos.json()['balance']['available_balance'], '2.00')
        self.assertEqual(pos.json()['entry']['transaction_type'], 'adjustment')

        # Sick leave prohibits negative balance -> deducting 3.00 from 2.00 fails
        neg_fail = self.req('post', 'leave/balances/adjust', {
            'employee_id': self.emp_a.pk,
            'leave_type_id': self.sick_leave.pk,
            'leave_year': 2026,
            'amount': '-3.00',
            'reason': 'Exceeds balance',
        })
        self.assertEqual(neg_fail.status_code, 400)

        # Override negative balance with reason succeeds for authorized HR/Owner
        neg_override = self.req('post', 'leave/balances/adjust', {
            'employee_id': self.emp_a.pk,
            'leave_type_id': self.sick_leave.pk,
            'leave_year': 2026,
            'amount': '-3.00',
            'reason': 'HR approved advance leave deduction',
            'override_negative_balance': True,
        })
        self.assertEqual(neg_override.status_code, 200, neg_override.content)
        self.assertEqual(neg_override.json()['balance']['available_balance'], '-1.00')

        # Annual leave allows up to -2.00 negative balance via policy
        LeavePolicyAssignment.objects.create(
            organization=self.org,
            employee=self.emp_a,
            leave_type=self.annual_leave,
            allow_negative_balance_override=True,
            max_negative_balance_override=Decimal('2.00'),
            created_by=self.owner,
            updated_by=self.owner,
        )
        al_ok = self.req('post', 'leave/balances/adjust', {
            'employee_id': self.emp_a.pk,
            'leave_type_id': self.annual_leave.pk,
            'leave_year': 2026,
            'amount': '-1.50',
            'reason': 'Advance annual adjustment within -2.00 limit',
        })
        self.assertEqual(al_ok.status_code, 200)
        al_too_low = self.req('post', 'leave/balances/adjust', {
            'employee_id': self.emp_a.pk,
            'leave_type_id': self.annual_leave.pk,
            'leave_year': 2026,
            'amount': '-1.00',
            'reason': 'Would go to -2.50',
        })
        self.assertEqual(al_too_low.status_code, 400)

        # Ledger immutability checks
        entry = LeaveLedgerEntry.objects.first()
        self.assertIsNotNone(entry)
        entry.reason = 'Tampered reason'
        with self.assertRaises(ValidationError):
            entry.save()
        with self.assertRaises(ValidationError):
            entry.delete()
        with self.assertRaises(ValidationError):
            LeaveLedgerEntry.objects.filter(pk=entry.pk).update(reason='Bulk tamper')
        with self.assertRaises(ValidationError):
            LeaveLedgerEntry.objects.filter(pk=entry.pk).delete()

    def test_historical_leave_uses_working_day_calculator_and_prevents_overlap(self):
        self.req('post', 'leave/balances/allocate', {
            'mode': 'opening',
            'leave_year': 2026,
            'employee_id': self.emp_a.pk,
        })

        # Dec 13 (Sun working) - Dec 14 (Org holiday) - Dec 15 (KTM Branch holiday)
        # - Dec 16 (Inactive holiday -> working) - Dec 17 (Thu working) = 3.00 chargeable days
        res = self.req('post', 'leave/historical', {
            'employee_id': self.emp_a.pk,
            'leave_type_id': self.annual_leave.pk,
            'start_date': '2026-12-13',
            'end_date': '2026-12-17',
            'duration_type': 'full',
            'reason': 'Backfill approved Dec leave prior to onboarding',
        })
        self.assertEqual(res.status_code, 201, res.content)
        data = res.json()
        self.assertEqual(data['charged_days'], '3.00')
        self.assertEqual(data['balances'][0]['used'], '3.00')
        self.assertEqual(data['balances'][0]['available_balance'], '6.07')
        self.assertTrue(data['entries'][0]['is_historical'])
        self.assertEqual(data['entries'][0]['transaction_type'], 'historical_entry')
        self.assertEqual(data['entries'][0]['amount'], '-3.00')

        # Overlapping dates rejected
        dup = self.req('post', 'leave/historical', {
            'employee_id': self.emp_a.pk,
            'leave_type_id': self.annual_leave.pk,
            'start_date': '2026-12-16',
            'end_date': '2026-12-18',
            'duration_type': 'full',
            'reason': 'Duplicate date',
        })
        self.assertEqual(dup.status_code, 400)

        # Half-day historical entry on non-overlapping working day (Dec 20, 2026 = Sunday)
        half = self.req('post', 'leave/historical', {
            'employee_id': self.emp_a.pk,
            'leave_type_id': self.annual_leave.pk,
            'start_date': '2026-12-20',
            'end_date': '2026-12-20',
            'duration_type': 'half',
            'half_day_session': 'morning',
            'reason': 'Morning half-day clinic visit',
        })
        self.assertEqual(half.status_code, 201, half.content)
        self.assertEqual(half.json()['charged_days'], '0.50')
        self.assertEqual(half.json()['balances'][0]['used'], '3.50')
        self.assertEqual(half.json()['balances'][0]['available_balance'], '5.57')

        # Holiday-only historical entry fails
        zero = self.req('post', 'leave/historical', {
            'employee_id': self.emp_a.pk,
            'leave_type_id': self.annual_leave.pk,
            'start_date': '2026-12-14',
            'end_date': '2026-12-15',
            'duration_type': 'full',
            'reason': 'Holidays only',
        })
        self.assertEqual(zero.status_code, 400)

    def test_optimistic_locking_scope_permissions_and_exports(self):
        self.req('post', 'leave/balances/allocate', {
            'mode': 'opening',
            'leave_year': 2026,
        })
        bal = LeaveBalance.objects.get(employee=self.emp_a, leave_type=self.annual_leave, leave_year=2026)

        # Optimistic version conflict -> 409
        conflict = self.req('post', 'leave/balances/adjust', {
            'employee_id': self.emp_a.pk,
            'leave_type_id': self.annual_leave.pk,
            'leave_year': 2026,
            'amount': '1.00',
            'reason': 'Version conflict test',
            'expected_version': bal.version + 5,
        })
        self.assertEqual(conflict.status_code, 409)

        # Matching expected_version succeeds and increments version
        ok = self.req('post', 'leave/balances/adjust', {
            'employee_id': self.emp_a.pk,
            'leave_type_id': self.annual_leave.pk,
            'leave_year': 2026,
            'amount': '1.00',
            'reason': 'Valid version adjustment',
            'expected_version': bal.version,
        })
        self.assertEqual(ok.status_code, 200)
        self.assertEqual(ok.json()['balance']['version'], bal.version + 1)

        # Branch Admin A can view Branch A only, blocked (403) from Branch B employee, 404 for foreign org
        self.client.force_login(self.admin_a_user)
        list_a = self.req('get', 'leave/balances')
        self.assertEqual(list_a.status_code, 200)
        emp_ids_visible = {row['employee']['id'] for row in list_a.json()['results']}
        self.assertEqual(emp_ids_visible, {self.admin_a_emp.pk, self.emp_a.pk})

        cross_branch_adj = self.req('post', 'leave/balances/adjust', {
            'employee_id': self.emp_b.pk,
            'leave_type_id': self.annual_leave.pk,
            'leave_year': 2026,
            'amount': '1.00',
            'reason': 'Unauthorized cross branch',
        })
        self.assertEqual(cross_branch_adj.status_code, 403)

        foreign_adj = self.req('post', 'leave/balances/adjust', {
            'employee_id': self.foreign_emp.pk,
            'leave_type_id': self.annual_leave.pk,
            'leave_year': 2026,
            'amount': '1.00',
            'reason': 'Cross org',
        })
        self.assertEqual(foreign_adj.status_code, 404)

        # Employee can view own balances & ledger, receives 403 for others or write endpoints
        self.client.force_login(self.emp_a_user)
        own_bal = self.req('get', 'leave/balances')
        self.assertEqual(own_bal.status_code, 200)
        self.assertEqual({r['employee']['id'] for r in own_bal.json()['results']}, {self.emp_a.pk})

        other_bal = self.req('get', 'leave/balances', {'employee': self.admin_a_emp.pk})
        self.assertEqual(other_bal.status_code, 403)

        own_led = self.req('get', 'leave/ledger', {'transaction_type': 'adjustment'})
        self.assertEqual(own_led.status_code, 200)
        self.assertEqual(own_led.json()['count'], 1)
        self.assertEqual(own_led.json()['results'][0]['employee']['id'], self.emp_a.pk)

        other_led = self.req('get', 'leave/ledger', {'employee': self.admin_a_emp.pk})
        self.assertEqual(other_led.status_code, 403)

        for ep, body_data in [
            ('leave/balances/adjust', {'employee_id': self.emp_a.pk, 'leave_type_id': self.annual_leave.pk, 'leave_year': 2026, 'amount': '1.00', 'reason': 'No'}),
            ('leave/balances/allocate', {'mode': 'opening', 'leave_year': 2026}),
            ('leave/historical', {'employee_id': self.emp_a.pk, 'leave_type_id': self.annual_leave.pk, 'start_date': '2026-12-20', 'end_date': '2026-12-20', 'reason': 'No'}),
        ]:
            blocked = self.req('post', ep, body_data)
            self.assertEqual(blocked.status_code, 403)

        # Exports (CSV, XLSX, Print)
        self.client.force_login(self.owner)
        for fmt, expected_ct in [
            ('csv', 'text/csv'),
            ('xlsx', 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'),
            ('print', 'text/html'),
        ]:
            b_exp = self.req('get', 'leave/balances', {'format': fmt})
            self.assertEqual(b_exp.status_code, 200)
            self.assertIn(expected_ct, b_exp['Content-Type'])
            l_exp = self.req('get', 'leave/ledger', {'format': fmt})
            self.assertEqual(l_exp.status_code, 200)
            self.assertIn(expected_ct, l_exp['Content-Type'])
