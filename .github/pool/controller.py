"""Supply jobs for a verified parent. This process runs only in the public controller."""
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
import os
import re
import secrets
import sys
import time

from api import GitHub, seal, Throttled
from profiles import PROFILES, labels, plan
from release_app import HOST

BRANCH='feature/ephemeral-runner-pool'
TARGET=HOST+'-security'
PRIVATE_REF='main' if HOST.endswith('/php-builder-windows') else 'feature/december-security'
PUBLIC='repos/'+HOST
PRIVATE='repos/'+TARGET


def demand(jobs, registrations, reserved=()):
    queued=Counter()
    assigned={j['runner_name'] for j in jobs if j.get('runner_name')}
    for job in jobs:
        if job['status']!='queued':
            continue
        requested=[v for v in job['labels'] if v.endswith('-sf')]
        if not requested:
            continue
        if len(requested)!=1 or requested[0] not in PROFILES or not set(job['labels'])<=set(labels(requested[0])):
            raise ValueError('Unsupported runner capability')
        queued[requested[0]]+=1
    available=Counter()
    seen=set()
    for row in registrations:
        if row['busy'] or row['name'] in assigned:
            continue
        if row['status']=='online':
            keys={v['name'] for v in row['labels']} & queued.keys()
            if len(keys)==1:
                available[keys.pop()]+=1
                seen.add(row['name'])
    for name,key in reserved:
        if name not in assigned and name not in seen:
            available[key]+=1
    return queued-available


def batches(needed, offset):
    for label,count in needed.items():
        images=PROFILES[label][2]
        counts=Counter(images[(offset+i)%len(images)] for i in range(count))
        for image,size in counts.items():
            # GitHub environment secrets are per slot. Split large matrices, never cap demand.
            for start in range(0,size,30):
                yield label,image,min(30,size-start)


class Controller:
    def __init__(self):
        if os.environ['GITHUB_REPOSITORY']!=HOST or os.environ['GITHUB_REF']!='refs/heads/'+BRANCH:
            raise ValueError('Unexpected controller repository or branch')
        self.api=GitHub()
        self.active={}
        self.owner=os.environ['GITHUB_RUN_ID']
        self.offset=0
        self.failures=Counter()

    def register(self,batch):
        label,image,count=batch
        pool=f'runner-pool-{self.owner}-{secrets.token_hex(8)}'
        slots=plan(pool,label,image,count)['include']
        route=PUBLIC+'/environments/'+pool
        state=dict(label=label,image=image,ids={},run=None,created=time.monotonic(),uncertain=False)
        self.active[pool]=state
        api=self.api.request
        api(route,'PUT',{'deployment_branch_policy':{'protected_branches':False,'custom_branch_policies':True}})
        api(route+'/deployment-branch-policies','POST',{'name':BRANCH,'type':'branch'})
        key=api(route+'/secrets/public-key')
        for slot in slots:
            name=pool+'-'+slot['arch']+'-'+slot['slot']
            answer=api(PRIVATE+'/actions/runners/generate-jitconfig','POST',
                       dict(name=name,runner_group_id=1,labels=labels(label),work_folder='_work'))
            state['ids'][name]=answer['runner']['id']
            value=seal(key['key'],answer['encoded_jit_config'])
            api(route+'/secrets/'+slot['secret'],'PUT',dict(key_id=key['key_id'],encrypted_value=value))
        state['uncertain']=True
        result=api(PUBLIC+'/actions/workflows/runner-pool.yml/dispatches','POST',dict(
            ref=BRANCH,return_run_details=True,inputs=dict(operation='serve',pool=pool,label=label,
                                                         image=image,count=str(count))))
        state['run']=int(result['workflow_run_id'])
        state['uncertain']=False
        print(f'Pool {state["run"]} requested {count} {label} hosts.',flush=True)

    def retire(self,pool,state,regs):
        api=self.api.request
        if state['uncertain']:
            matches=[w for w in self.api.pages(PUBLIC+'/actions/workflows/runner-pool.yml/runs?branch='+BRANCH,
                                               'workflow_runs') if w['display_title']=='Runner pool '+pool]
            if len(matches)!=1:
                raise RuntimeError('Could not reconcile the dispatch. Do not replay.')
            state['run']=matches[0]['id']
            state['uncertain']=False
        if state['run']:
            run=api(PUBLIC+'/actions/runs/'+str(state['run']),cache=True)
            if run['display_title']!='Runner pool '+pool or run['head_branch']!=BRANCH:
                raise ValueError('Pool ownership mismatch')
            if run['status']!='completed':
                return False
            if run['conclusion']=='failure':
                self.failures[state['label']]+=1
        for name,rid in state['ids'].items():
            row=regs.get(name)
            if row and (row['id']!=rid or row['busy'] or row['status']!='offline'):
                return False
        for name,rid in state['ids'].items():
            if name in regs:
                api(PRIVATE+'/actions/runners/'+str(rid),'DELETE',missing=True)
        api(PUBLIC+'/environments/'+pool,'DELETE',missing=True)
        del self.active[pool]
        return True

    def serve(self):
        parent=os.environ['PARENT']
        attempt=os.environ['ATTEMPT']
        if not re.fullmatch('[1-9][0-9]*',parent) or not re.fullmatch('[1-9][0-9]*',attempt):
            raise ValueError('Invalid workflow identity')
        route=PRIVATE+'/actions/runs/'+parent
        started=time.monotonic()
        while True:
            run=self.api.request(route,cache=True)
            if (not run['repository']['private'] or run['repository']['full_name']!=TARGET
                or run['event']!='workflow_dispatch' or run['head_branch']!=PRIVATE_REF
                or run['id']!=int(parent) or not run['path'].startswith('.github/workflows/')):
                raise ValueError('Unexpected parent')
            done=run['status']=='completed' or run['run_attempt']!=int(attempt)
            if done and not self.active:
                return
            jobs=[] if done else self.api.pages(route+'/jobs?filter=latest','jobs')
            regs={r['name']:r for r in self.api.pages(PRIVATE+'/actions/runners','runners')}
            for pool,state in list(self.active.items()):
                if not any(n in regs for n in state['ids']) or done or time.monotonic()-state['created']>150:
                    self.retire(pool,state,regs)
            if done and not self.active:
                return
            reservations=[(name,state['label']) for state in self.active.values() for name in state['ids']
                          if name in regs or time.monotonic()-state['created']<100]
            todo=demand(jobs,list(regs.values()),reservations)
            if any(self.failures[label]>=3 for label in todo):
                raise RuntimeError('Repeated boot failure. Inspect host workflow logs.')
            if todo:
                print('Uncovered slots:',sum(todo.values()),flush=True)
                with ThreadPoolExecutor(max_workers=5) as executor:
                    list(executor.map(self.register,batches(todo,self.offset)))
                self.offset+=1
            if time.monotonic()-started>5*3600+45*60:
                raise RuntimeError('Controller lease expired. Resume from live registrations.')
            time.sleep(35 if self.active else 20)


if __name__=='__main__':
    controller=Controller()
    try:
        if sys.argv[1]=='check':
            data=controller.api.request(PRIVATE)
            assert data['private'] and data['full_name']==TARGET
            controller.api.request(PRIVATE+'/actions/runners?per_page=1')
            print('The restricted controller can read its target and runner registrations.')
        else:
            controller.serve()
    except BaseException as exc:
        print('::error::Runner controller stopped ('+type(exc).__name__+'). No private job logs were collected.')
        if not controller.api.blocked:
            try:
                regs={r['name']:r for r in controller.api.pages(PRIVATE+'/actions/runners','runners')}
                for pool,state in list(controller.active.items()):
                    controller.retire(pool,state,regs)
            except Exception:
                print('Deferred cleanup of unfinished hosts.')
        sys.exit(1)
