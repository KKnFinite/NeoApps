from datetime import date, datetime, timedelta
import unittest
from unittest.mock import patch

from app.extensions import db
from app.models import (SortDateOperation, SortDateMission, StaffingPerson, StaffingUnit,
                         StaffingWorkAssignment, SortDateParkingAssignment, NeoErmacDoorPull)
from app.models.staffing_account_identity import StaffingAccountIdentity
from tests import test_gateway_shell as fixtures


def seed(g, user, count=8, flights=6):
    day = date(2026, 4, 12)
    op = SortDateOperation(gateway_id=g.id, gateway_code=g.code, sort_name='night', sort_date=day,
                           second_wave_window_minutes=15)
    area = StaffingUnit(name='Ramp', unit_type='work_area')
    db.session.add_all([op,area])
    db.session.flush()
    for i in range(count):
        p = StaffingPerson(first_name=['Alex','Casey','Dana','Jamie','Kai','Morgan','Riley','Taylor'][i%8],
            last_name=['Bennett','Jones','Torres','Shaw','Kim','Reed','James','Wright'][i%8],
            classification='part_time_supervisor', employee_id=str(10000+i), seniority_date=day)
        db.session.add(p)
        db.session.flush()
        db.session.add(StaffingWorkAssignment(person_id=p.id,work_area_unit_id=area.id))
        if not i:
            ident=db.session.get(StaffingAccountIdentity,user.id)
            if not ident:
                ident=StaffingAccountIdentity(user_id=user.id)
                db.session.add(ident)
            ident.state,ident.person_id,ident.evidence='linked',p.id,'test'
    for i in range(flights):
        tail = f"N{[410,310,510,110][i%4]+i}UP"
        dest = 'MCI PHX EWR SDF MDT MSP PHL DFW'.split()[i%8]
        db.session.add(SortDateParkingAssignment(sort_date_operation_id=op.id,tail_number=tail,
            ramp_code='A',position_code='A%02d'%(i+1)))
        for outbound in (False,True):
            planned = datetime(2026,4,12,21,30)+timedelta(minutes=i*8+outbound*125)
            m=SortDateMission(sort_date_operation_id=op.id,gateway_code=g.code,sort_date=day,sort_name='night',
                mission_type='departure' if outbound else 'arrival',flight_number='UPS%04d'%(601+outbound*400+i),
                origin=g.code if outbound else dest,destination=dest if outbound else g.code,
                assigned_tail_number=tail,planned_datetime_local=planned,planned_datetime_utc=planned+timedelta(hours=5),
                wave='2' if i>=3 else '1')
            db.session.add(m)
            db.session.flush()
            if outbound:
                db.session.add(NeoErmacDoorPull(gateway_id=g.id,sort_date_operation_id=op.id,
                    sort_date_mission_id=m.id,door=str(i+11),destination=dest))
    db.session.commit()
    return op


class RampTests(unittest.TestCase):
    tearDown=fixtures.GatewayShellTest.tearDown

    def setUp(self):
        fixtures.GatewayShellTest.setUp(self)
        self.op=seed(self.gateway,self.user)
        stub=patch('app.neonodes.neoreptile.routes.current_operational_sort_operation',return_value=self.op)
        stub.start()
        self.addCleanup(stub.stop)

    def get(self,page='sim'):
        return self.client.get('/neoreptile/state/'+page).get_json()

    def edit(self,field,value,mid=2,section='',page='sim',key='',status=200,version=None):
        response=self.client.post('/neoreptile/state/'+page,json={
            'version':version or self.get(page)['version'],
            'change':dict(field=field,value=value,mission=mid,section=section,key=key)})
        self.assertEqual(response.status_code,status,response.data[:180])
        return (response.get_json(silent=True) or {}).get('data',{})

    def test_roster(self):
        self.edit('nick','Ace',page='crews',key='p1')
        self.edit('nick','ACE',page='crews',key='p2',status=400)
        self.edit('add',['Temp','One'],page='crews')
        self.assertEqual(len(self.get()['data']['crew']),9)
        self.edit('active',False,page='crews',key='p1')
        self.edit('slot','p1',section='topside',status=400)

    def test_sections(self):
        self.edit('slot','p1',section='belly_31',status=400)
        self.edit('v31','20')
        self.edit('slot','p1',section='belly_31')
        self.edit('slot','p2',section='topside')
        self.assertEqual(len(self.get('mine')['data']['rows']),1)
        self.edit('done',True,section='belly_31',page='mine')
        self.edit('done',False,section='belly_31',page='mine')
        self.edit('v31','0')
        r=next(x for x in self.get()['data']['rows'] if x['id']==2)
        self.assertEqual(r['slots'],{'topside':'p2'})
        self.assertEqual(r['fields']['v31'],0)

    def test_authority(self):
        rev=self.get()['version']
        self.edit('slot','p1',section='topside')
        self.edit('slot','p2',section='topside',version=rev,status=409)
        self.edit('rlc','00:01',page='mine')
        self.assertIsNotNone(db.session.get(SortDateMission,2).ramp_load_completed_at_utc)
        self.edit('rlc','',page='mine')
        self.edit('block_in','21:33',1)
        self.edit('walk','22:20',1)
        self.edit('walk','',1)
        self.assertIsNotNone(db.session.get(SortDateMission,1).actual_block_in_datetime_utc)
        self.edit('walk','21:00',1,page='mine',status=403)

    def test_operator(self):
        with patch('app.neonodes.neoreptile.routes.editor',return_value=False):
            self.assertTrue(self.client.get('/neoreptile').location.endswith('/mine'))
            self.assertEqual(self.client.get('/neoreptile/crews').status_code,403)
            self.edit('slot','p2',section='topside',status=403)
            self.edit('rlc','00:22',page='mine',status=403)
