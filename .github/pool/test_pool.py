import io
import os
import unittest
from unittest.mock import patch, MagicMock
from urllib.error import HTTPError

import api
import controller as pool
import profiles
import worker


class Routing(unittest.TestCase):
    def test_demand(self):
        job={'status':'queued','labels':['ubuntu-24-arm-sf']}
        idle={'busy':False,'name':'a','status':'online','labels':[{'name':job['labels'][0]}]}
        self.assertEqual(pool.demand([job]*4,[idle],[('a',job['labels'][0]),('b',job['labels'][0])]),{'ubuntu-24-arm-sf':2})
        self.assertEqual(pool.demand([job],[dict(idle,busy=True)]),{'ubuntu-24-arm-sf':1})
        self.assertFalse(pool.demand([dict(job,labels=['ubuntu-24.04'])],[]))
        for bad in [['bad-sf'],['ubuntu-24-sf','ARM64']]:
            with self.assertRaises(ValueError):
                pool.demand([dict(job,labels=bad)],[])

    def test_all_profiles_accept_matching_hardware_only(self):
        for key,(platform,arch,images) in profiles.PROFILES.items():
            self.assertTrue(key.endswith('-sf'))
            self.assertEqual(profiles.labels(key)[2],arch.upper())
            worker.host_spec(platform,arch)
            for image in images:
                m=profiles.plan('runner-pool-12-'+'a'*16,key,image,2)
                self.assertEqual([x['secret'] for x in m['include']],['JIT_1','JIT_2'])
                if '-native-' in key:
                    self.assertNotIn('nscloud',image)
                    if arch=='arm64':
                        self.assertNotIn('blacksmith',image)
        with self.assertRaises(ValueError):
            profiles.plan('release-pool-controller','ubuntu-24-sf','ubuntu-24.04',1)
        with self.assertRaises(ValueError):
            profiles.plan('runner-pool-12-'+'a'*16,'ubuntu-24-sf','windows-2022',1)
        self.assertEqual(sum(n for _,_,n in pool.batches({'ubuntu-24-sf':490},0)),490)
        self.assertEqual(worker.child_environment({'PATH':'bin','RELEASE_APP_PRIVATE_KEY':'x',
                         'GH_TOKEN':'x','RELEASE_FALLBACK_PAT':'x','RUNNER_JIT_CONFIG':'x'}),{'PATH':'bin'})

    def test_fail_closed_or_retry_once(self):
        for code,headers,retries in [(403,{'X-RateLimit-Remaining':'0'},1),
                   (403,{'X-RateLimit-Remaining':'1'},0),(429,{'Retry-After':'60'},0),(401,{},0),(500,{},0)]:
            with patch.dict(os.environ,RELEASE_FALLBACK_PAT='secondary'), \
                 patch('api.release_app.token',return_value='primary'), \
                 patch('urllib.request.build_opener') as op:
                response=MagicMock()
                response.__enter__.return_value.read.return_value=b'{}'
                op.return_value.open.side_effect=[HTTPError('test',code,'denied',headers,io.BytesIO()),response]
                client=api.GitHub()
                if retries:
                    self.assertEqual(client.request('repos/setup-php/example','POST',{}),{})
                    self.assertEqual(op.return_value.open.call_args.args[0].get_header('Authorization'),'Bearer secondary')
                else:
                    with self.assertRaises(RuntimeError):
                        client.request('repos/setup-php/example','POST',{})
                self.assertEqual(op.return_value.open.call_count,1+retries)
