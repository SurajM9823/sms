import json
import tempfile
import uuid
from datetime import timedelta
from decimal import Decimal
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.utils import timezone
from .models import User, Organization, Branch, Role, Designation, Employee, Customer, Inquiry, Project, WorkItem, WorkEvent, CustomerActivity


@override_settings(PASSWORD_HASHERS=['django.contrib.auth.hashers.MD5PasswordHasher'])
class WorkTests(TestCase):
    def setUp(self):
        self.owner=User.objects.create_user(username='owner')
        self.org=Organization.objects.create(owner=self.owner,name='Showroom')
        self.branch=Branch.objects.create(organization=self.org,name='Main',code='main')
        self.other=Branch.objects.create(organization=self.org,name='Other',code='other')
        self.designation=Designation.objects.create(organization=self.org,name='Engineer')
        self.user=User.objects.create_user(username='engineer',branch=self.branch,is_organization_user=False)
        self.employee=Employee.objects.create(user=self.user,designation=self.designation,phone='9800000001')
        self.second_user=User.objects.create_user(username='second',branch=self.branch,is_organization_user=False)
        self.second=Employee.objects.create(user=self.second_user,designation=self.designation,phone='9800000002')
        self.customer=Customer.objects.create(organization=self.org,branch=self.branch,name='Customer',mobile='9800000003')
        self.project=Project.objects.create(organization=self.org,branch=self.branch,customer=self.customer,name='Kitchen')
        self.client.force_login(self.owner)

    def create(self, **overrides):
        payload={'title':'Measure kitchen','work_type':'Site visit','customer':self.customer.pk,'project':self.project.pk,'branch':self.branch.pk,
                 'assigned_employee':self.employee.pk,'due_at':(timezone.now()+timedelta(days=1)).isoformat(),'priority':'High',
                 'location':'Site A','instructions':'Measure floor','request_id':str(uuid.uuid4()),**overrides}
        response=self.client.post('/api/workspace/work/',json.dumps(payload),content_type='application/json')
        self.assertEqual(response.status_code,201,response.content)
        return response.json(),payload

    def action(self, record, action, **data):
        return self.client.post(f'/api/workspace/work/{record["id"]}/',json.dumps({'action':action,'version':record['version'],**data}),content_type='application/json')

    def submit(self, record):
        return self.action(record,'submit',outcome='Measured floor; tiling needs correction.',occurred_at=(timezone.now()-timedelta(hours=1)).replace(second=0,microsecond=0).isoformat(),next_action='Prepare quotation',next_date='2027-01-01')

    def test_complete_review_and_history(self):
        record,_=self.create()
        self.client.force_login(self.user)
        response=self.action(record,'start');self.assertEqual(response.status_code,200,response.content)
        response=self.submit(response.json());self.assertEqual(response.status_code,200,response.content)
        submitted=response.json();self.assertEqual(submitted['status'],'Submitted')
        self.assertNotIn('approve',submitted['actions'])
        self.assertEqual(self.action(submitted,'approve').status_code,400)
        self.client.force_login(self.owner)
        response=self.action(submitted,'approve',notes='Measurements verified')
        self.assertEqual(response.status_code,200,response.content)
        self.assertEqual(response.json()['status'],'Approved')
        self.assertEqual([e['action'] for e in response.json()['history']],['Assigned','start','submit','approve'])
        self.assertEqual(CustomerActivity.objects.filter(activity_type='Site visit').count(),1)
        report=self.client.get('/api/workspace/site-visits/').json()
        self.assertEqual(report['count'],1);self.assertEqual(report['results'][0]['project'],'Kitchen')

    def test_return_reassign_preserves_previous_work(self):
        record,_=self.create();self.client.force_login(self.user)
        record=self.submit(record).json();self.client.force_login(self.owner)
        self.assertEqual(self.action(record,'return').status_code,400)
        response=self.action(record,'return',notes='Check the corners');self.assertEqual(response.status_code,200,response.content)
        returned=response.json()
        response=self.action(returned,'reassign',assigned_employee=self.second.pk,notes='Second engineer to correct measurements')
        self.assertEqual(response.status_code,200,response.content)
        record=response.json();self.assertEqual(record['assigned_employee']['id'],self.second.pk)
        self.assertEqual(record['history'][1]['snapshot']['employee_id'],self.employee.pk)
        self.assertIn('Measured floor',record['history'][1]['snapshot']['outcome'])
        self.client.force_login(self.user)
        self.assertEqual(self.client.get(f'/api/workspace/work/{record["id"]}/').status_code,404)
        self.client.force_login(self.second_user)
        response=self.action(record,'submit',outcome='Corners corrected',occurred_at=record['occurred_at'])
        self.assertEqual(response.status_code,200,response.content)
        self.assertEqual(CustomerActivity.objects.filter(activity_type='Site visit').count(),1)

    def test_stale_action_and_retries_do_not_duplicate(self):
        record,payload=self.create()
        response=self.client.post('/api/workspace/work/',json.dumps(payload),content_type='application/json')
        self.assertEqual(response.status_code,200);self.assertEqual(WorkItem.objects.count(),1)
        self.client.force_login(self.user)
        self.assertEqual(self.action(record,'start').status_code,200)
        self.assertEqual(self.submit(record).status_code,400)
        self.assertEqual(WorkEvent.objects.count(),2)

    def test_branch_scope_and_self_assignment(self):
        record,_=self.create()
        role=Role.objects.create(organization=self.org,name='Manager',can_manage_users=True)
        outsider=User.objects.create_user(username='other',branch=self.other,role=role,is_organization_user=False)
        self.client.force_login(outsider)
        self.assertEqual(self.client.get('/api/workspace/work/').json()['count'],0)
        self.assertEqual(self.client.get(f'/api/workspace/work/{record["id"]}/').status_code,404)
        self.client.force_login(self.user)
        response=self.client.post('/api/workspace/work/',json.dumps({'title':'Other employee','work_type':'Site visit','customer':self.customer.pk,
            'branch':self.branch.pk,'assigned_employee':self.second.pk,'priority':'Medium','due_at':timezone.now().isoformat(),'request_id':str(uuid.uuid4())}),content_type='application/json')
        self.assertEqual(response.status_code,400)

    def test_project_customer_relationship_and_required_issue_project(self):
        other_customer=Customer.objects.create(organization=self.org,branch=self.branch,name='Other',mobile='9800000004')
        for overrides in [{'customer':other_customer.pk},{'project':None,'work_type':'Project issue'},{'branch':self.other.pk}]:
            payload={'title':'Issue','work_type':'Site visit','customer':self.customer.pk,'project':self.project.pk,'branch':self.branch.pk,'assigned_employee':self.employee.pk,'priority':'Medium','due_at':timezone.now().isoformat(),'request_id':str(uuid.uuid4()),**overrides}
            response=self.client.post('/api/workspace/work/',json.dumps(payload),content_type='application/json')
            self.assertEqual(response.status_code,400,response.content)
        self.assertEqual(WorkItem.objects.count(),0)

    def test_visit_can_link_to_both_its_inquiry_and_project(self):
        inquiry = Inquiry.objects.create(
            customer=self.customer, branch=self.branch, registered_by=self.owner,
            source='Phone inquiry', requirements='Measure the kitchen.',
            request_id=uuid.uuid4(), request_fingerprint='test',
        )
        record, _ = self.create(inquiry=inquiry.pk)
        work = WorkItem.objects.get(pk=record['id'])
        self.assertEqual(work.inquiry_id, inquiry.pk)
        self.assertEqual(work.project_id, self.project.pk)
        self.assertEqual(record['inquiry_id'], inquiry.pk)
        self.assertEqual(record['project']['id'], self.project.pk)

    def test_visit_location_coordinates_are_saved_when_selected_from_a_map(self):
        record, _ = self.create(latitude='27.7172', longitude='85.3240')
        self.assertEqual(Decimal(record['latitude']), Decimal('27.7172'))
        self.assertEqual(Decimal(record['longitude']), Decimal('85.3240'))
        work = WorkItem.objects.get(pk=record['id'])
        self.assertEqual(work.latitude, Decimal('27.7172'))
        self.assertEqual(work.longitude, Decimal('85.3240'))

    def test_legacy_visits_and_filters_exports(self):
        CustomerActivity.objects.create(customer=self.customer,branch=self.branch,recorded_by=self.user,is_initial=False,activity_type='Site visit',notes='Legacy visit',occurred_at=timezone.now())
        response=self.client.get('/api/workspace/site-visits/',{'employee':self.employee.pk,'status':'Recorded activity'})
        self.assertEqual(response.json()['count'],1)
        for endpoint in ['work','site-visits']:
            self.assertEqual(self.client.get(f'/api/workspace/{endpoint}/',{'from':'2027-02-01','to':'2027-01-01'}).status_code,400)
            for fmt in ['csv','xlsx','print']:
                response=self.client.get(f'/api/workspace/{endpoint}/',{'format':fmt})
                self.assertEqual(response.status_code,200,response.content)
        response=self.client.get('/api/workspace/site-visits/',{'format':'csv','search':'Legacy'})
        self.assertIn('Legacy visit',response.content.decode())

    def test_photos_are_private_and_validated(self):
        record,_=self.create()
        with tempfile.TemporaryDirectory() as root, override_settings(MEDIA_ROOT=root):
            endpoint=f'/api/workspace/work/{record["id"]}/attachments/'
            response=self.client.post(endpoint,{'file':SimpleUploadedFile('report.pdf',b'%PDF-1.4 test')})
            self.assertEqual(response.status_code,201,response.content)
            download=f'{endpoint}{response.json()["id"]}/'
            response=self.client.get(download);self.assertEqual(response.status_code,200);response.close()
            self.assertEqual(self.client.post(endpoint,{'file':SimpleUploadedFile('fake.png',b'<script>bad</script>')}).status_code,400)
            self.client.force_login(self.second_user)
            self.assertEqual(self.client.get(download).status_code,404)

    def test_submitter_cannot_approve_own_submission_on_behalf_of_employee(self):
        record,_=self.create()
        response=self.submit(record);self.assertEqual(response.status_code,200,response.content)
        self.assertNotIn('approve',response.json()['actions'])
        self.assertEqual(self.action(response.json(),'approve').status_code,400)
