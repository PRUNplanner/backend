from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import pytest
from core.services.cache_manager import CacheManager
from django.db import connection, transaction
from django.urls import reverse
from django.utils import timezone
from gamedata.gamedata_cache_manager import CXPC
from gamedata.models import GameExchangeCXPC
from gamedata.tasks import gamedata_warm_market_summary, refresh_exchange_analytics
from rest_framework import status
from tests.fixtures.fxt_fio_ship_data import fio_ship_data
from tests.fixtures.fxt_fio_sites_data import fio_sites_data
from tests.fixtures.fxt_fio_storage_data import fio_storage_data
from tests.fixtures.fxt_fio_warehouse_data import fio_warehouse_data

pytestmark = pytest.mark.django_db


def test_list_recipes(api_client, recipe_factory):
    recipe_factory(_quantity=3)

    response = api_client.get(reverse('data:recipe-list'))

    assert response.status_code == 200
    assert len(response.data) == 3


def test_list_materials(api_client, material_factory):
    material_factory(_quantity=3)

    response = api_client.get(reverse('data:material-list'))

    assert response.status_code == 200
    assert len(response.data) == 3


def test_list_buildings(api_client, building_factory):
    building_factory(_quantity=3)

    response = api_client.get(reverse('data:building-list'))

    assert response.status_code == 200
    assert len(response.data) == 3


class TestGamePlanetViewSet:
    def test_list(self, api_client, planet_factory):
        planet_factory(_quantity=3)

        response = api_client.get(reverse('data:planet-list'))

        assert response.status_code == 200
        assert len(response.data) == 3

    def test_retrieve(self, api_client, planet_factory):
        planet_natural_id = 'OT-580b'
        planet_factory(planet_natural_id=planet_natural_id)

        url = reverse('data:planet-detail', kwargs={'planet_natural_id': planet_natural_id})
        response = api_client.get(url)

        assert response.status_code == 200
        assert response.data['planet_natural_id'] == planet_natural_id

    def test_retrieve_no_production_fees(self, api_client, planet_factory):
        planet_natural_id = 'OT-580b'
        planet_factory(planet_natural_id=planet_natural_id)

        url = reverse('data:planet-detail', kwargs={'planet_natural_id': planet_natural_id})
        response = api_client.get(url)

        assert response.status_code == 200
        assert response.data['production_fees'] is None

    def test_retrieve_production_fees(self, api_client, planet_factory, production_fee_factory):
        planet_natural_id = 'OT-580b'
        planet = planet_factory(planet_natural_id=planet_natural_id, currency_code='NCC')

        production_fee_factory(
            planet=planet, category='AGRICULTURE', workforce_level='PIONEER', fee_amount=1.5, fee_currency='NCC'
        )
        production_fee_factory(
            planet=planet, category='AGRICULTURE', workforce_level='SCIENTIST', fee_amount=3.0, fee_currency='NCC'
        )
        production_fee_factory(
            planet=planet, category='CHEMISTRY', workforce_level='SETTLER', fee_amount=2.25, fee_currency='NCC'
        )

        url = reverse('data:planet-detail', kwargs={'planet_natural_id': planet_natural_id})
        response = api_client.get(url)

        assert response.status_code == 200
        assert response.data['production_fees'] == {
            'currency': 'NCC',
            'fees': {
                'AGRICULTURE': [1.5, 0.0, 0.0, 0.0, 3.0],
                'CHEMISTRY': [0.0, 2.25, 0.0, 0.0, 0.0],
            },
        }

    def test_multiple(self, api_client, planet_factory):
        planet_natural_ids = ['OT-580b', 'ZV-759b', 'EW-688c']

        for pid in planet_natural_ids:
            planet_factory(planet_natural_id=pid)
        response = api_client.post(reverse('data:planet-multiple'), data=planet_natural_ids, format='json')

        assert response.status_code == 200
        assert len(response.data) == 3
        assert response.data[0]['planet_natural_id'] in planet_natural_ids
        assert response.data[1]['planet_natural_id'] in planet_natural_ids
        assert response.data[2]['planet_natural_id'] in planet_natural_ids

    def test_search_single(self, api_client, planet_factory):
        planet_natural_ids = ['OT-580b', 'OT-758c', 'EW-688c']

        for pid in planet_natural_ids:
            planet_factory(planet_natural_id=pid)

        response = api_client.get(reverse('data:planet-search-single', kwargs={'search_term': 'OT-'}))

        assert response.status_code == 200
        assert len(response.data) == 2
        assert response.data[0]['planet_natural_id'] in planet_natural_ids
        assert response.data[1]['planet_natural_id'] in planet_natural_ids

        response_short = api_client.get(reverse('data:planet-search-single', kwargs={'search_term': 'x'}))
        assert response_short.status_code == 400

    def test_popr(self, api_client, planet_factory, popr_factory):
        planet = planet_factory(planet_natural_id='OT-580b')

        response = api_client.get(reverse('data:planet-infrastructure', kwargs={'planet_natural_id': 'OT-580b'}))
        assert response.status_code == 404

        _popr = popr_factory(planet=planet)
        response_exist = api_client.get(reverse('data:planet-infrastructure', kwargs={'planet_natural_id': 'OT-580b'}))
        assert response_exist.status_code == 200

    def test_search(self, api_client, planet_factory):

        search_data = {
            'materials': [],
            'cogc_programs': [],
            'must_be_fertile': True,
            'environment_rocky': True,
            'environment_gaseous': True,
            'environment_low_gravity': True,
            'environment_high_gravity': True,
            'environment_low_pressure': True,
            'environment_high_pressure': True,
            'environment_low_temperature': True,
            'environment_high_temperature': True,
            'must_have_localmarket': False,
            'must_have_chamberofcommerce': False,
            'must_have_warehouse': False,
            'must_have_administrationcenter': False,
            'must_have_shipyard': False,
        }

        planet_factory(planet_natural_id='Fertile', fertility_type=True)
        planet_factory(planet_natural_id='Not-Fertile', fertility_type=False)

        response = api_client.post(reverse('data:planet-search'), data=search_data, format='json')

        assert response.status_code == 200
        assert len(response.data) == 1


class GameExchangeViewSet:
    def test_list_exchanges_logic(self, api_client, exchange_analytics_factory):
        url = reverse('data:exchange-list')  # Adjust namespace if needed
        now = timezone.now().date()
        stale_date = now - timedelta(days=5)

        # 1. Create a STALE record (Old date)
        exchange_analytics_factory(
            ticker='FUEL', exchange_code='AI1', calendar_date=stale_date, vwap_7d=100, avg_traded_7d=10
        )

        # 2. Create an ACTIVE record (Recent date + metrics > 0)
        exchange_analytics_factory(ticker='IRON', exchange_code='NC1', calendar_date=now, vwap_7d=50, avg_traded_7d=5)

        # 3. Create an INACTIVE record (Recent date but 0 metrics)
        exchange_analytics_factory(ticker='GOLD', exchange_code='CI1', calendar_date=now, vwap_7d=0, avg_traded_7d=0)

        # 4. Create a record with IGNORED exchange code
        exchange_analytics_factory(ticker='VOID', exchange_code='BAD_EXC')

        response = api_client.get(url)

        assert response.status_code == status.HTTP_200_OK

        # We expect 3 valid records (AI1, NC1, CI1), ignoring BAD_EXC
        data = response.json()
        assert len(data) == 3

        # Verify Annotations
        # Use a dict lookup for easy verification
        results = {item['ticker']: item for item in data}

        assert results['FUEL']['exchange_status'] == 'STALE'
        assert results['IRON']['exchange_status'] == 'ACTIVE'
        assert results['GOLD']['exchange_status'] == 'INACTIVE'

        # Verify ticker_id Concat logic
        assert results['IRON']['ticker_id'] == 'IRON.NC1'

    def test_distinct_ordering_logic(self, api_client, exchange_analytics_factory):
        """
        In SQLite, we expect both records to be returned.
        We verify the order_by ensures the newest record is first.
        """
        url = reverse('data:exchange-list')

        exchange_analytics_factory(ticker='H2O', exchange_code='AI1', date_epoch=1000)
        exchange_analytics_factory(ticker='H2O', exchange_code='AI1', date_epoch=5000)

        response = api_client.get(url)
        data = response.json()

        h2o_records = [i for i in data if i['ticker'] == 'H2O']

        # Because we are in SQLite, we get 2 records instead of 1
        assert len(h2o_records) == 2

        # Crucial: Verify the first record is the one with the LATEST epoch (5000)
        assert h2o_records[0]['date_epoch'] == 5000
        assert h2o_records[1]['date_epoch'] == 1000

    def test_csv_export_format_and_headers(self, api_client, exchange_analytics_factory):

        exchange_analytics_factory(ticker='FUEL', exchange_code='AI1', date_epoch=12345)

        url = reverse('data:exchanges-list-csv')
        response = api_client.get(url)

        assert response.status_code == status.HTTP_200_OK
        assert response['Content-Type'] == 'text/csv; charset=utf-8'

        content = response.content.decode('utf-8')
        lines = content.splitlines()

        expected_header = (
            'ticker,exchange_code,ticker_id,date_epoch,calendar_date,exchange_status,'
            'vwap_daily,vwap_7d,vwap_30d,traded_daily,sum_traded_7d,sum_traded_30d,'
            'avg_traded_7d,avg_traded_30d'
        )

        assert lines[0] == expected_header

        assert 'FUEL,AI1' in lines[1]


class TestGameStorageViewSet:
    def test_retrieve_storage(self, api_client, user_factory, fio_playerdata_factory):

        user_1 = user_factory(id=1)
        user_2 = user_factory(id=2)

        _fio_playerdata = fio_playerdata_factory(
            user=user_1,
            storage_data=fio_storage_data,
            site_data=fio_sites_data,
            warehouse_data=fio_warehouse_data,
            ship_data=fio_ship_data,
        )

        url = reverse('data:storage-retrieve')

        # user must be authenticated
        response_noauth = api_client.get(url)
        assert response_noauth.status_code == 401

        # user retrieves data
        response_good = api_client.as_user(user_1).get(url)
        assert response_good.status_code == 200

        # user has no data, gets 404
        response_404 = api_client.as_user(user_2).get(url)
        assert response_404.status_code == 404

        # row created but never successfully refreshed, still {} defaults, gets 404
        fio_playerdata_empty = fio_playerdata_factory(
            user=user_2,
        )
        response_empty = api_client.as_user(user_2).get(url)
        assert response_empty.status_code == 404

        fio_playerdata_empty.storage_data = [{'StorageId': 'invalid'}]
        fio_playerdata_empty.save()
        response_validationerror = api_client.as_user(user_2).get(url)
        assert response_validationerror.status_code == 400


class TestExchangeCXPCViewSet:
    def test_cxpc_ticker(self, api_client, exchange_cxpc_factory):

        exchange_cxpc_factory(ticker='DW', exchange_code='AI1', _quantity=10)
        exchange_cxpc_factory(ticker='RAT', exchange_code='AI1', _quantity=5)

        url = reverse('data:cxpc-market-data-ticker', kwargs={'ticker': 'DW'})
        response = api_client.get(url)
        assert response.status_code == 200
        assert len(response.data) == 10

        exchange_cxpc_factory(ticker='DW', exchange_code='IC1', _quantity=3)

        url_code = reverse('data:cxpc-market-data-full', kwargs={'ticker': 'DW', 'exchange_code': 'IC1'})
        response_exchange = api_client.get(url_code)
        assert response_exchange.status_code == 200
        assert len(response_exchange.data) == 3

        for code in ['CI2', 'NC2']:
            exchange_cxpc_factory(ticker='DW', exchange_code=code, _quantity=2)
            url_ci2 = reverse('data:cxpc-market-data-full', kwargs={'ticker': 'DW', 'exchange_code': code})
            assert len(api_client.get(url_ci2).data) == 2

        url_wrong = reverse('data:cxpc-market-data-full', kwargs={'ticker': 'DW', 'exchange_code': 'foo'})
        response_wrong = api_client.get(url_wrong)
        assert response_wrong.status_code == 400

    @pytest.mark.usefixtures('locmem_cache')
    def test_cxpc_sparklines(self, api_client, exchange_cxpc_factory):
        today = int(timezone.now().timestamp() * 1000) // 86_400_000 * 86_400_000
        exchange_cxpc_factory(ticker='RAT', exchange_code='AI1', date_epoch=today, volume=300, traded=3)
        exchange_cxpc_factory(ticker='RAT', exchange_code='IC1', date_epoch=today, volume=100, traded=1)

        url = reverse('data:cxpc-sparklines', kwargs={'exchange_code': 'UNIVERSE'})
        first = api_client.get(url)
        assert first.status_code == 200
        assert first['X-Cache-Hit'] == '0'
        body = first.json()
        assert body['exchange'] == 'UNIVERSE'
        assert body['days'] == 30
        assert len(body['series']['RAT']) == 30
        assert body['series']['RAT'][-1] == 100.0
        assert body['series']['RAT'][0] is None

        assert api_client.get(url)['X-Cache-Hit'] == '1'

        short = api_client.get(url, {'days': 7}).json()
        assert len(short['series']['RAT']) == 7

    @pytest.mark.usefixtures('locmem_cache')
    def test_cxpc_sparklines_vwap_7d_for_chosen_tickers(self, api_client, exchange_cxpc_factory):
        today = int(timezone.now().timestamp() * 1000) // 86_400_000 * 86_400_000
        for ticker in ['RAT', 'DW', 'FE']:
            exchange_cxpc_factory(
                ticker=ticker, exchange_code='AI1', date_epoch=today - 86_400_000, volume=100, traded=1
            )
            exchange_cxpc_factory(ticker=ticker, exchange_code='AI1', date_epoch=today, volume=300, traded=1)
        url = reverse('data:cxpc-sparklines', kwargs={'exchange_code': 'AI1'})
        daily = api_client.get(url).json()

        body = api_client.get(url, {'metric': 'vwap_7d', 'tickers': 'RAT,DW,XYZ'}).json()

        # vwap_7d ends yesterday: today's rows don't count
        assert set(body['series']) == {'RAT', 'DW'}
        assert len(body['series']['RAT']) == 30
        assert body['series']['RAT'][-2:] == [None, 100.0]
        assert daily['series']['RAT'][-2:] == [100.0, 300.0]
        assert set(daily['series']) == {'RAT', 'DW', 'FE'}

    @pytest.mark.parametrize(
        ('exchange', 'query'),
        [
            ('foo', {}),
            ('AI1', {'days': 0}),
            ('AI1', {'days': 91}),
            ('AI1', {'metric': 'vwap_90d'}),
            ('AI1', {'tickers': ','.join(f'T{i:02}' for i in range(51))}),
        ],
    )
    def test_cxpc_sparklines_invalid(self, api_client, exchange, query):
        url = reverse('data:cxpc-sparklines', kwargs={'exchange_code': exchange})
        assert api_client.get(url, query).status_code == 400


@pytest.mark.usefixtures('locmem_cache')
class TestMarketSummary:
    URL = '/data/market/summary/'

    def test_anonymous_gets_every_field(self, api_client, exchange_cxpc_factory, material_factory):
        today = int(timezone.now().timestamp() * 1000) // 86_400_000 * 86_400_000
        material_factory(ticker='RAT', name='rations', category_name='consumables (basic)')
        exchange_cxpc_factory(ticker='RAT', exchange_code='AI1', date_epoch=today - 86_400_000, volume=300, traded=3)

        response = api_client.get(reverse('data:market-summary'))

        assert reverse('data:market-summary') == self.URL
        assert response.status_code == 200
        body = response.json()
        assert set(body) == {'as_of', 'start', 'days', 'turnover_daily', 'index', 'sectors', 'materials'}
        assert body['as_of'] == today - 86_400_000
        assert set(body['index']) == {'base', 'combined', 'per_exchange', 'per_sector', 'members', 'coverage'}
        assert set(body['materials'][0]) == {
            'ticker',
            'name',
            'category',
            'sector',
            'turnover_30d',
            'turnover_7d',
            'units_7d',
            'vwap_7d',
            'vwap_30d',
            'change_pct',
            'spark',
            'is_flat',
            'turnover_7d_by_exchange',
        }
        assert body['materials'][0]['vwap_7d'] == 100.0

    def test_second_request_hits_and_a_cxpc_refresh_invalidates(self, api_client, django_assert_num_queries):
        assert api_client.get(self.URL)['X-Cache-Hit'] == '0'

        with django_assert_num_queries(0):
            assert api_client.get(self.URL)['X-Cache-Hit'] == '1'

        with patch('django.db.connection.cursor'), patch('gamedata.tasks.gamedata_warm_market_summary.delay'):
            refresh_exchange_analytics()
        assert api_client.get(self.URL)['X-Cache-Hit'] == '0'

    def test_warm_task_builds_the_entry_before_the_next_visitor(self, api_client):
        CacheManager.invalidate(CXPC)

        # neither a build nor a cache hit returns False (task health reads False as a failure)
        assert gamedata_warm_market_summary() is None
        assert gamedata_warm_market_summary() is None

        assert api_client.get(self.URL)['X-Cache-Hit'] == '1'


DAY_MS = 86_400_000


def _today() -> int:
    return int(timezone.now().timestamp() * 1000) // DAY_MS * DAY_MS


def _day(epoch: int) -> str:
    return datetime.fromtimestamp(epoch / 1000, tz=UTC).date().isoformat()


class TestCXPCDaily:
    URL = '/data/cxpc/daily/'
    CSV_URL = '/data/cxpc/daily/csv/'

    @pytest.fixture
    def bars(self, exchange_cxpc_factory) -> None:
        # 9 days of RAT and DW on AI1, RAT on IC1 and UNIVERSE: the last 7 days are in range, 2 older ones not
        for offset in range(9):
            epoch = _today() - offset * DAY_MS
            for ticker in ['RAT', 'DW']:
                exchange_cxpc_factory(ticker=ticker, exchange_code='AI1', date_epoch=epoch, open_p=10 + offset)
            for exchange in ['IC1', 'UNIVERSE']:
                exchange_cxpc_factory(ticker='RAT', exchange_code=exchange, date_epoch=epoch)

    def test_urls(self):
        assert reverse('data:cxpc-daily') == self.URL
        assert reverse('data:cxpc-daily-csv') == self.CSV_URL

    @pytest.mark.usefixtures('bars')
    def test_rows_of_one_exchange_equal_the_per_ticker_rows_in_order(self, api_client):
        since = _today() - 6 * DAY_MS
        response = api_client.get(self.URL, {'since': _day(since), 'exchange': 'AI1'})

        assert response.status_code == 200
        body = response.json()
        assert body['since'] == _day(since)
        assert body['until'] == _day(_today())
        assert body['exchange'] == 'AI1'
        rows = body['rows']
        assert len(rows) == 14
        assert [(r['date_epoch'], r['ticker']) for r in rows[:2]] == [(since, 'DW'), (since, 'RAT')]
        assert rows == sorted(rows, key=lambda r: (r['date_epoch'], r['exchange_code'], r['ticker']))

        for ticker in ['RAT', 'DW']:
            per_ticker = api_client.get(reverse('data:cxpc-market-data-full', args=[ticker, 'AI1'])).json()
            in_range = sorted((r for r in per_ticker if r['date_epoch'] >= since), key=lambda r: r['date_epoch'])
            assert [r for r in rows if r['ticker'] == ticker] == in_range

        assert api_client.get(self.URL, {'days': 7, 'exchange': 'AI1'}).json() == body

    @pytest.mark.usefixtures('bars')
    def test_without_exchange_returns_every_exchange(self, api_client):
        body = api_client.get(self.URL, {'days': 7}).json()

        assert body['exchange'] is None
        assert {r['exchange_code'] for r in body['rows']} == {'AI1', 'IC1', 'UNIVERSE'}
        assert len(body['rows']) == 7 * 4

    @pytest.mark.parametrize('exchange', ['CI2', 'NC2'])
    def test_ci2_and_nc2_are_accepted(self, api_client, exchange_cxpc_factory, exchange):
        exchange_cxpc_factory(ticker='RAT', exchange_code=exchange, date_epoch=_today())

        body = api_client.get(self.URL, {'days': 7, 'exchange': exchange}).json()

        assert body['exchange'] == exchange
        assert [r['exchange_code'] for r in body['rows']] == [exchange]

    def test_until_bounds_the_range(self, api_client, exchange_cxpc_factory):
        for offset in range(3):
            exchange_cxpc_factory(ticker='RAT', exchange_code='AI1', date_epoch=_today() - offset * DAY_MS)
        day = _day(_today() - DAY_MS)

        rows = api_client.get(self.URL, {'since': day, 'until': day}).json()['rows']

        assert [r['date_epoch'] for r in rows] == [_today() - DAY_MS]

    @pytest.mark.parametrize(
        ('query', 'field'),
        [
            ({'days': 8}, 'days'),
            ({'days': 32, 'exchange': 'AI1'}, 'days'),
            ({'since': 'TODAY-7'}, 'until'),
            ({'since': 'TODAY-31', 'exchange': 'AI1'}, 'until'),
            ({}, 'since'),
            ({'since': 'TODAY-1', 'days': 2}, 'since'),
            ({'days': 2, 'until': 'TODAY-1'}, 'until'),
            ({'since': 'TODAY-1', 'until': 'TODAY-2'}, 'until'),
            ({'since': '2026-13-01'}, 'since'),
            ({'days': 0}, 'days'),
            ({'days': 1_000_000}, 'days'),
            ({'days': 1, 'exchange': 'XX1'}, 'exchange'),
        ],
    )
    def test_invalid_query_is_a_400_naming_the_field(self, api_client, query, field):
        query = {
            k: _day(_today() - int(v.split('-')[1]) * DAY_MS) if str(v).startswith('TODAY-') else v
            for k, v in query.items()
        }

        response = api_client.get(self.URL, query)

        assert response.status_code == 400
        assert set(response.json()) == {field}

    def test_the_largest_ranges_pass(self, api_client):
        assert api_client.get(self.URL, {'days': 7}).status_code == 200
        assert api_client.get(self.URL, {'days': 31, 'exchange': 'AI1'}).status_code == 200

    @pytest.mark.usefixtures('bars')
    def test_csv_has_a_header_and_the_same_rows(self, api_client):
        rows = api_client.get(self.URL, {'days': 7, 'exchange': 'AI1'}).json()['rows']

        response = api_client.get(self.CSV_URL, {'days': 7, 'exchange': 'AI1'})

        assert response.status_code == 200
        assert response['Content-Type'].startswith('text/csv')
        lines = response.content.decode().splitlines()
        assert lines[0] == 'ticker,exchange_code,date_epoch,open_p,close_p,high_p,low_p,volume,traded'
        assert len(lines) == len(rows) + 1
        first = dict(zip(lines[0].split(','), lines[1].split(','), strict=True))
        assert (first['ticker'], int(first['date_epoch']), float(first['open_p'])) == (
            rows[0]['ticker'],
            rows[0]['date_epoch'],
            rows[0]['open_p'],
        )

    def test_csv_400_names_the_field(self, api_client):
        response = api_client.get(self.CSV_URL, {'days': 8})

        assert response.status_code == 400
        assert 'days' in response.content.decode()

    @pytest.mark.usefixtures('locmem_cache')
    def test_second_request_hits_and_a_cxpc_refresh_invalidates(
        self, api_client, exchange_cxpc_factory, django_assert_num_queries
    ):
        exchange_cxpc_factory(ticker='RAT', exchange_code='AI1', date_epoch=_today() - DAY_MS)
        query = {'days': 7, 'exchange': 'AI1'}
        first = api_client.get(self.URL, query)
        assert first['X-Cache-Hit'] == '0'

        with django_assert_num_queries(0):
            assert api_client.get(self.URL, query)['X-Cache-Hit'] == '1'

        exchange_cxpc_factory(ticker='RAT', exchange_code='AI1', date_epoch=_today())
        CacheManager.invalidate(CXPC)  # what each CXPC refresh does
        after = api_client.get(self.URL, query)
        assert after['X-Cache-Hit'] == '0'
        assert [r['date_epoch'] for r in after.json()['rows']] == [_today() - DAY_MS, _today()]

    def test_the_query_uses_the_exchange_date_index(self):
        qs = GameExchangeCXPC.objects.filter(
            exchange_code__in=['AI1'], date_epoch__gte=_today() - 6 * DAY_MS, date_epoch__lt=_today() + DAY_MS
        )
        with transaction.atomic():
            if connection.vendor == 'postgresql':
                # an empty table is cheaper to scan; this only asks whether the index can serve the filter
                with connection.cursor() as cursor:
                    cursor.execute('SET LOCAL enable_seqscan = off')
            plan = qs.explain()

        assert 'cxpc_exchange_date_idx' in plan


@pytest.mark.usefixtures('locmem_cache')
class TestCXPCThrottles:
    """Per IP: the per-ticker routes share 120/min, daily JSON and CSV share 30/min, the rest is not limited."""

    def test_per_ticker_routes_share_a_limit_that_leaves_the_rest_alone(self, api_client):
        for i in range(120):
            url = f'/data/cxpc/T{i}/' if i % 2 else f'/data/cxpc/T{i}/AI1/'
            assert api_client.get(url).status_code == 200

        limited = api_client.get('/data/cxpc/RAT/AI1/')
        assert limited.status_code == 429
        assert int(limited['Retry-After']) > 0
        assert api_client.get('/data/cxpc/RAT/').status_code == 429

        assert api_client.get('/data/cxpc/daily/', {'days': 1}).status_code == 200
        assert api_client.get('/data/cxpc/spark/AI1/').status_code == 200
        assert api_client.get('/data/market/summary/').status_code == 200

    def test_daily_json_and_csv_share_a_limit_apart_from_the_per_ticker_one(self, api_client):
        for i in range(30):
            url = '/data/cxpc/daily/csv/' if i % 2 else '/data/cxpc/daily/'
            assert api_client.get(url, {'days': 1}).status_code == 200

        limited = api_client.get('/data/cxpc/daily/', {'days': 1})
        assert limited.status_code == 429
        assert int(limited['Retry-After']) > 0
        assert api_client.get('/data/cxpc/daily/csv/', {'days': 1}).status_code == 429

        assert api_client.get('/data/cxpc/RAT/AI1/').status_code == 200
