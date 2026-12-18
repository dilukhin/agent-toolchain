import copy
import json
from pathlib import Path
import unittest
from scripts import routerai_prices as prices
from scripts import routerai_billing_review as billing


def fixture():
    eps=[{'tag':p,'pricing':{'prompt':r,'seconds':r,'completion':'0'},
          'pricing_units':billing.UNITS.copy(),'supported_apis':[],'variable_pricings':[]}
         for p,r in [('deepinfra','0.0003'),('groq','0.001')]]
    arch={'input_modalities':['audio'],'output_modalities':['transcription']}
    spec={'api':billing.API,'billing_contract':billing.CONTRACT,'ceilings':{
        k:{'unit':u,'rub':'0' if k=='completion' else billing.CEILING_RUB} for k,u in billing.UNITS.items()}}
    return {billing.MODEL:{'architecture':arch}},{billing.MODEL:{'data':{'id':billing.MODEL,'endpoints':eps}}},{'schema':1,'models':{billing.MODEL:spec}}


def candidate(parts=None):
    return prices.build_candidate(*(parts or fixture()),checked_at='2026-11-02T10:00:00Z')


def scoped_parts():
    live, routes, policy = fixture()
    policy["models"][billing.MODEL]["billing_contract"] = billing.SCOPED_CONTRACT
    endpoints = routes[billing.MODEL]["data"]["endpoints"]
    endpoints.append({**copy.deepcopy(endpoints[1]), "tag": "primeintellect"})
    return live, routes, policy


class TurboContractTests(unittest.TestCase):
    def test_documented_duration_does_not_relabel_raw_token_prices(self):
        v=candidate();m=v['content']['models'][billing.MODEL]
        self.assertEqual(m['status'],'available');self.assertNotIn('billing_review',m)
        self.assertEqual(m['endpoints'][0]['pricing']['prompt'],'0.0003')
        self.assertEqual(m['endpoints'][0]['pricing_units']['prompt'],'token')
        self.assertEqual(m['endpoints'][0]['supported_apis'],[])
        self.assertEqual(len(m['billing_contract']['routes']),2)
        self.assertEqual(m['billing_contract']['reservation'],{'floor_seconds':'60','quantum_seconds':'1'})
        prices.verify(v,published=False)

    def test_shape_or_route_changes_remove_financial_admission(self):
        for mutation in ('add','remove','unit','variable','component','prompt','completion','architecture','api','bad-api-shape'):
            parts=fixture();eps=parts[1][billing.MODEL]['data']['endpoints']
            if mutation=='add':eps.append({**copy.deepcopy(eps[0]),'tag':'new'})
            elif mutation=='remove':eps.pop()
            elif mutation=='unit':eps[0]['pricing_units']['seconds']='token'
            elif mutation=='variable':eps[0]['variable_pricings']=[{'threshold':1}]
            elif mutation=='component':eps[0]['pricing']['request']='0'
            elif mutation=='prompt':eps[0]['pricing']['prompt']='0.0002'
            elif mutation=='completion':eps[0]['pricing']['completion']='0.001'
            elif mutation=='architecture':parts[0][billing.MODEL]['architecture']['input_modalities']=['audio','text']
            elif mutation=='api':eps[0]['supported_apis']=['chat']
            else:eps[0]['supported_apis']='audio/transcriptions'
            with self.subTest(mutation=mutation):
                try:v=candidate(parts)
                except prices.PriceError:continue
                self.assertEqual(v['content']['models'][billing.MODEL]['status'],'unpriced')
                prices.verify(v,published=False)

    def test_rehashed_normalization_or_policy_cannot_change_reserve(self):
        for field in ('reservation','ceiling','sources','routes','openapi_sha256','profile'):
            v=candidate();v['content']['models'][billing.MODEL]['billing_contract'][field]='forged'
            v['snapshot_id']=prices.digest(v['content'])
            with self.subTest(field=field),self.assertRaises(prices.PriceError):prices.verify(v,published=False)
        parts=fixture();parts[2]['models'][billing.MODEL]['billing_contract']='unknown'
        with self.assertRaises(prices.PriceError):candidate(parts)

    def test_ceiling_and_loss_of_route_preserve_last_good(self):
        v=candidate();old=prices.approve(v,None,candidate_sha='a'*40,run_id=1,at='2026-11-02T10:01:00Z')
        parts=fixture();parts[1][billing.MODEL]['data']['endpoints'][1]['pricing'].update(prompt='0.00131',seconds='0.00131')
        with self.assertRaises(prices.PriceError):candidate(parts)
        parts=fixture();parts[1][billing.MODEL]['data']['endpoints'].pop()
        changed=candidate(parts);changed['source_checked_at']='2026-11-02T11:00:00Z'
        with self.assertRaises(prices.PriceError):prices.approve(changed,old,candidate_sha='b'*40,run_id=2,at='2026-11-02T11:01:00Z')

    def test_shared_fixture_is_exact_producer_output(self):
        p=Path(__file__).parent/'fixtures/routerai_turbo_contract.json'
        expected=prices.approve(candidate(),None,candidate_sha='a'*40,run_id=1,at='2026-11-02T10:01:00Z')
        self.assertEqual(json.loads(p.read_text()),expected)

    def test_new_provider_is_excluded_and_schema_one_migrates(self):
        new = candidate(scoped_parts())
        model = new["content"]["models"][billing.MODEL]
        self.assertEqual(new["schema"], 2)
        self.assertEqual(model["excluded_routes"], {"primeintellect": "unreviewed-provider"})
        self.assertEqual([ep["provider"] for ep in model["endpoints"]], ["deepinfra", "groq"])
        fixture_path = Path(__file__).parent / "fixtures/routerai_turbo_contract.json"
        old = json.loads(fixture_path.read_text())
        new["source_checked_at"] = "2026-11-02T11:00:00Z"
        published = prices.approve(new, old, candidate_sha="b" * 40, run_id=2, at="2026-11-02T11:01:00Z")
        self.assertEqual(json.loads(fixture_path.with_name("routerai_turbo_scoped.json").read_text()), published)
        late_old = candidate()
        late_old["source_checked_at"] = "2026-11-02T12:00:00Z"
        with self.assertRaisesRegex(prices.PriceError, "schema rollback"):
            prices.approve(late_old, published, candidate_sha="c" * 40, run_id=3, at="2026-11-02T12:01:00Z")

    def test_missing_or_unsafe_routes_are_excluded_individually(self):
        parts = scoped_parts()
        endpoints = parts[1][billing.MODEL]["data"]["endpoints"]
        endpoints[1]["pricing"].update(prompt="0.00131", seconds="0.00131")
        model = candidate(parts)["content"]["models"][billing.MODEL]
        self.assertEqual(model["excluded_routes"]["groq"], "price-over-ceiling")
        self.assertEqual([route["provider"] for route in model["billing_contract"]["routes"]], ["deepinfra"])
        endpoints.pop(0)
        new = candidate(parts)
        model = new["content"]["models"][billing.MODEL]
        self.assertEqual(model["excluded_routes"]["deepinfra"], "provider-missing")
        self.assertEqual(model["status"], "unpriced")
        self.assertNotIn("billing_contract", model)
        old = prices.approve(candidate(scoped_parts()), None, candidate_sha="a" * 40, run_id=1, at="2026-11-02T10:01:00Z")
        new["source_checked_at"] = "2026-11-02T11:00:00Z"
        self.assertEqual(prices.approve(new, old, candidate_sha="b" * 40, run_id=2,
                                       at="2026-11-02T11:01:00Z")["schema"], 2)

    def test_scoped_contract_contains_exactly_the_remaining_route(self):
        for allowed, blocked in (("groq", "deepinfra"), ("deepinfra", "groq")):
            with self.subTest(allowed=allowed):
                parts = scoped_parts()
                endpoints = parts[1][billing.MODEL]["data"]["endpoints"]
                for ep in endpoints:
                    if ep["tag"] == blocked:
                        ep["pricing"].update(prompt="0.00131", seconds="0.00131")
                new = prices.verify(candidate(parts), published=False)
                model = new["content"]["models"][billing.MODEL]
                self.assertEqual(model["excluded_routes"], {
                    blocked: "price-over-ceiling", "primeintellect": "unreviewed-provider",
                })
                self.assertEqual([ep["provider"] for ep in model["endpoints"]], [allowed])
                routes = model["billing_contract"]["routes"]
                self.assertEqual([route["provider"] for route in routes], [allowed])
                routes.append({**routes[0], "provider": blocked})
                new["snapshot_id"] = prices.digest(new["content"])
                with self.assertRaisesRegex(prices.PriceError, "invalid documented billing contract"):
                    prices.verify(new, published=False)

    def test_scoped_profile_cannot_be_forged_or_stripped(self):
        for mutation in ("provider", "overlap", "profile", "missing-model"):
            new = candidate(scoped_parts())
            models = new["content"]["models"]
            model = models[billing.MODEL]
            if mutation == "provider":
                model["endpoints"][0]["provider"] = "not-reviewed"
            elif mutation == "overlap":
                model["excluded_routes"]["groq"] = "unreviewed-provider"
            elif mutation == "profile":
                del model["billing_contract"]
            else:
                del models[billing.MODEL]
            new["snapshot_id"] = prices.digest(new["content"])
            with self.subTest(mutation=mutation), self.assertRaises(prices.PriceError):
                prices.verify(new, published=False)
