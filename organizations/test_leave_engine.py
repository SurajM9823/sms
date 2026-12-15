import json
from datetime import date
from decimal import Decimal
from django.test import TestCase, override_settings
from .models import (
    Branch,
    Designation,
    Employee,
    Holiday,
    LeavePolicyAssignment,
    LeaveType,
    Organization,
    Role,
    User,
    WorkSchedule,
)


@override_settings(PASSWORD_HASHERS=['django.contrib.auth.hashers.MD5PasswordHasher'])
class LeavePolicyAndCalculatorTests(TestCase):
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
            user=self.admin_a_user, designation=self.designation, joined_on=date(2024, 1, 1),
        )
        self.emp_a_user = User.objects.create_user(
            username='emp_a', first_name='Emp', last_name='A',
            branch=self.branch_a, role=self.emp_role, is_organization_user=False,
        )
        self.emp_a = Employee.objects.create(
            user=self.emp_a_user, designation=self.designation, joined_on=date(2026, 7, 1),
        )
        self.emp_b_user = User.objects.create_user(
            username='emp_b', first_name='Emp', last_name='B',
            branch=self.branch_b, role=self.emp_role, is_organization_user=False,
        )
        self.emp_b = Employee.objects.create(
            user=self.emp_b_user, designation=self.designation, joined_on=date(2025, 1, 1),
        )

        self.foreign_owner = User.objects.create_user(username='foreign_owner')
        self.foreign_org = Organization.objects.create(owner=self.foreign_owner, name='Foreign Org')

        WorkSchedule.objects.create(organization=self.org, branch=None, weekly_off_days=['sat'], updated_by=self.owner)
        Holiday.objects.create(organization=self.org, branch=None, date=date(2026, 12, 14), name='Org Monday Holiday', is_active=True, created_by=self.owner)
        Holiday.objects.create(organization=self.org, branch=self.branch_a, date=date(2026, 12, 15), name='Branch A Tuesday Holiday', is_active=True, created_by=self.owner)
        Holiday.objects.create(organization=self.org, branch=None, date=date(2026, 12, 16), name='Inactive Holiday', is_active=False, created_by=self.owner)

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

    def test_leave_type_crud_validation_and_permissions(self):
        res = self.req('post', 'leave/types', {
            'name': 'Annual Leave',
            'code': 'al',
            'is_paid': True,
            'allocation_mode': 'opening',
            'annual_quota': '18.00',
            'prorate_on_join': True,
            'probation_days': 90,
            'allow_during_probation': False,
            'carry_forward_limit': '5.00',
            'carry_forward_expiry_months': 3,
            'allow_negative_balance': False,
            'max_negative_balance': '0',
            'advance_notice_days': 2,
            'max_consecutive_days': '10',
            'requires_attachment': True,
            'attachment_required_after_days': '3',
            'allow_half_day': True,
            'count_intervening_non_working_days': False,
            'is_active': True,
        })
        self.assertEqual(res.status_code, 201, res.content)
        lt = res.json()
        self.assertEqual(lt['code'], 'AL')

        # Duplicate name or code rejected
        self.assertEqual(self.req('post', 'leave/types', {'name': 'annual leave', 'code': 'AL2', 'annual_quota': '5', 'probation_days': 0, 'carry_forward_limit': '0', 'max_negative_balance': '0', 'advance_notice_days': 0}).status_code, 400)
        self.assertEqual(self.req('post', 'leave/types', {'name': 'Other Leave', 'code': 'AL', 'annual_quota': '5', 'probation_days': 0, 'carry_forward_limit': '0', 'max_negative_balance': '0', 'advance_notice_days': 0}).status_code, 400)

        # Branch Admin & Employee cannot create/edit/delete leave types
        for actor in (self.admin_a_user, self.emp_a_user):
            self.client.force_login(actor)
            self.assertEqual(self.req('get', 'leave/types').status_code, 200)
            self.assertEqual(self.req('post', 'leave/types', {'name': 'Unpaid', 'code': 'UL', 'annual_quota': '0', 'probation_days': 0, 'carry_forward_limit': '0', 'max_negative_balance': '0', 'advance_notice_days': 0}).status_code, 403)
            self.assertEqual(self.req('patch', f'leave/types/{lt["id"]}', {'name': 'Tamper'}).status_code, 403)
            self.assertEqual(self.req('delete', f'leave/types/{lt["id"]}').status_code, 403)

        # Foreign owner cannot see leave type
        self.client.force_login(self.foreign_owner)
        self.assertEqual(self.req('get', f'leave/types/{lt["id"]}').status_code, 404)

    def test_policy_assignments_inheritance_and_self_approval_prevention(self):
        lt = LeaveType.objects.create(
            organization=self.org, name='Sick Leave', code='SL', annual_quota=Decimal('12.00'),
            advance_notice_days=1, allow_half_day=True, created_by=self.owner,
        )

        # Cannot assign employee as their own approver
        self_assign = self.req('post', 'leave/assignments', {
            'employee': self.emp_a.pk,
            'leave_type': lt.pk,
            'primary_approver': self.emp_a_user.pk,
        })
        self.assertEqual(self_assign.status_code, 400)

        # Branch-level assignment sets admin_a as primary and owner as alternative
        br_assign = self.req('post', 'leave/assignments', {
            'branch': self.branch_a.pk,
            'leave_type': None,
            'annual_quota_override': '15.00',
            'primary_approver': self.admin_a_user.pk,
            'alternative_approver': self.owner.pk,
        })
        self.assertEqual(br_assign.status_code, 201, br_assign.content)

        # Delete LeaveType blocked while assignment references it? First test employee-specific assignment
        emp_assign = self.req('post', 'leave/assignments', {
            'employee': self.emp_a.pk,
            'leave_type': lt.pk,
            'weekly_off_days_override': ['sun'],
            'advance_notice_days_override': 0,
        })
        self.assertEqual(emp_assign.status_code, 201, emp_assign.content)
        self.assertEqual(self.req('delete', f'leave/types/{lt.pk}').status_code, 400)

        # Preview for admin_a_emp (who is named primary_approver on branch_a): self-approval MUST be blocked!
        preview_admin = self.req('post', 'leave/calculate-preview', {
            'leave_type': lt.pk,
            'employee': self.admin_a_emp.pk,
            'start_date': '2026-12-10',
            'end_date': '2026-12-10',
        }).json()
        self.assertTrue(preview_admin['approvers']['self_approval_blocked'])
        self.assertEqual(preview_admin['approvers']['effective_approvers'][0]['id'], self.owner.pk)

        # Branch A admin cannot create assignment for Branch B
        self.client.force_login(self.admin_a_user)
        self.assertEqual(self.req('post', 'leave/assignments', {'branch': self.branch_b.pk}).status_code, 404)
        self.assertEqual(self.req('post', 'leave/assignments', {'employee': self.emp_b.pk}).status_code, 404)

    def test_working_day_calculator_holidays_weekly_offs_half_day_and_intervening_rule(self):
        lt_excl = LeaveType.objects.create(
            organization=self.org, name='Casual Leave', code='CL', annual_quota=Decimal('12.00'),
            allow_half_day=True, count_intervening_non_working_days=False,
            requires_attachment=True, attachment_required_after_days=Decimal('2.00'),
            created_by=self.owner,
        )
        # Range: Fri 2026-12-11 .. Thu 2026-12-17 (7 calendar days)
        # 11 Fri (work), 12 Sat (weekly off), 13 Sun (work), 14 Mon (org holiday),
        # 15 Tue (Branch A holiday, working for Branch B), 16 Wed (inactive holiday -> work), 17 Thu (work)
        res_a = self.req('post', 'leave/calculate-preview', {
            'leave_type': lt_excl.pk,
            'branch': self.branch_a.pk,
            'start_date': '2026-12-11',
            'end_date': '2026-12-17',
            'as_of_date': '2026-12-01',
        })
        self.assertEqual(res_a.status_code, 200, res_a.content)
        data_a = res_a.json()
        self.assertEqual(data_a['calendar_days'], 7)
        self.assertEqual(data_a['working_days'], 4)
        self.assertEqual(data_a['holiday_days'], 2)
        self.assertEqual(data_a['weekly_off_days'], 1)
        self.assertEqual(data_a['charged_days'], '4.00')
        self.assertTrue(data_a['attachment_required'])

        # Same dates for Branch B (no Branch A Tuesday holiday): 5 working days
        data_b = self.req('post', 'leave/calculate-preview', {
            'leave_type': lt_excl.pk,
            'branch': self.branch_b.pk,
            'start_date': '2026-12-11',
            'end_date': '2026-12-17',
            'as_of_date': '2026-12-01',
        }).json()
        self.assertEqual(data_b['charged_days'], '5.00')

        # Sandwich / intervening rule on Fri 2026-12-11 .. Sun 2026-12-13 (Sat is weekly off in between)
        lt_sandwich = LeaveType.objects.create(
            organization=self.org, name='Sandwich Leave', code='SW', annual_quota=Decimal('10.00'),
            count_intervening_non_working_days=True, allow_half_day=False, created_by=self.owner,
        )
        sw = self.req('post', 'leave/calculate-preview', {
            'leave_type': lt_sandwich.pk,
            'branch': self.branch_b.pk,
            'start_date': '2026-12-11',
            'end_date': '2026-12-13',
        }).json()
        self.assertEqual(sw['working_days'], 2)
        self.assertEqual(sw['intervening_counted_days'], 1)
        self.assertEqual(sw['charged_days'], '3.00')

        # Half-day allowed vs disallowed
        half_ok = self.req('post', 'leave/calculate-preview', {
            'leave_type': lt_excl.pk,
            'branch': self.branch_b.pk,
            'start_date': '2026-12-11',
            'end_date': '2026-12-11',
            'duration_type': 'half_am',
        }).json()
        self.assertEqual(half_ok['charged_days'], '0.50')
        self.assertTrue(half_ok['eligible'])

        half_warn = self.req('post', 'leave/calculate-preview', {
            'leave_type': lt_sandwich.pk,
            'branch': self.branch_b.pk,
            'start_date': '2026-12-11',
            'end_date': '2026-12-11',
            'duration_type': 'half_pm',
        }).json()
        self.assertFalse(half_warn['eligible'])
        self.assertTrue(any('Half-day' in w for w in half_warn['warnings']))

        # Multi-day half-day invalid
        self.assertEqual(self.req('post', 'leave/calculate-preview', {
            'leave_type': lt_excl.pk,
            'start_date': '2026-12-11',
            'end_date': '2026-12-12',
            'duration_type': 'half_am',
        }).status_code, 400)

    def test_probation_proration_accrual_notice_and_employee_scope(self):
        lt_accrual = LeaveType.objects.create(
            organization=self.org, name='Earned Leave', code='EL',
            allocation_mode='monthly_accrual', annual_quota=Decimal('12.00'),
            prorate_on_join=True, probation_days=180, allow_during_probation=False,
            advance_notice_days=3, max_consecutive_days=Decimal('2.00'),
            created_by=self.owner,
        )
        # emp_a joined 2026-07-01: probation ends 2026-12-28; as_of 2026-12-10
        # 2026-12-11 starts in 1 day (<3 notice), during probation, and 3 working days > max 2
        res = self.req('post', 'leave/calculate-preview', {
            'leave_type': lt_accrual.pk,
            'employee': self.emp_a.pk,
            'start_date': '2026-12-11',
            'end_date': '2026-12-16',
            'as_of_date': '2026-12-10',
        }).json()
        self.assertFalse(res['eligible'])
        self.assertTrue(res['entitlement']['in_probation'])
        self.assertTrue(res['entitlement']['prorated'])
        self.assertTrue(any('probation' in w for w in res['warnings']))
        self.assertTrue(any('advance notice' in w for w in res['warnings']))
        self.assertTrue(any('maximum consecutive' in w for w in res['warnings']))

        # Regular employee cannot preview another employee or branch
        self.client.force_login(self.emp_a_user)
        self.assertEqual(self.req('post', 'leave/calculate-preview', {
            'leave_type': lt_accrual.pk,
            'employee': self.emp_b.pk,
            'start_date': '2026-12-11',
            'end_date': '2026-12-11',
        }).status_code, 403)
        self.assertEqual(self.req('post', 'leave/calculate-preview', {
            'leave_type': lt_accrual.pk,
            'branch': self.branch_b.pk,
            'start_date': '2026-12-11',
            'end_date': '2026-12-11',
        }).status_code, 403)
