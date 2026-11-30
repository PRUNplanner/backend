from datetime import date, timedelta
from itertools import chain
from typing import Any, cast

import structlog
from api.renderers import SafeCSVRenderer
from core.services.cache_manager import CacheManager
from django.db import connection
from django.db.models import Case, CharField, F, OuterRef, Q, QuerySet, Subquery, Value, When
from django.db.models.functions import Concat
from django.http import HttpResponse
from django.shortcuts import get_object_or_404
from django.utils import timezone
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiExample, OpenApiRequest, OpenApiResponse, extend_schema, inline_serializer
from gamedata.api.serializer import (
    CXPC_EXCHANGES,
    PLANET_IDS_SCHEMA,
    CXPCDailyQuerySerializer,
    CXPCSparklinesQuerySerializer,
    CXPCSparklinesSerializer,
    GameBuildingSerializer,
    GameExchangeCXPCSerializer,
    GameExchangeSerializer,
    GameMaterialSerializer,
    GamePlanetInfrastructureReportSerializer,
    GamePlanetSerializer,
    GameRecipeSerializer,
    GameStorageSerializer,
    MarketSummarySerializer,
    PlanetIdsSerializer,
    PlanetSearchIndexSerializer,
    PlanetSearchSerializer,
)
from gamedata.fio.schemas import (
    FIOUserShipSiteSchema,
    FIOUserSiteSchema,
    FIOUserSiteWarehouseSchema,
    FIOUserStorageSchema,
    FIOWebhookRootSchema,
)
from gamedata.gamedata_cache_manager import (
    BUILDINGS,
    CXPC,
    EXCHANGES,
    MATERIALS,
    PLANET,
    PLANET_LIST,
    PLANET_SEARCH_INDEX,
    RECIPES,
    STORAGE,
)
from gamedata.models import (
    GameBuilding,
    GameExchange,
    GameExchangeAnalytics,
    GameExchangeCXPC,
    GameFIOPlayerData,
    GameMaterial,
    GamePlanet,
    GamePlanetInfrastructureReport,
    GameRecipe,
    queryset_gameplanet,
)
from gamedata.services.cxpc_sparklines import DAY_MS, build_sparklines, utc_today_epoch
from gamedata.services.market_summary import MARKET_SUMMARY_ENDPOINT, build_market_summary
from gamedata.services.planet_cache import build_planet_list, build_planet_search_index
from gamedata.services.planet_search import GamePlanetSearchService
from gamedata.tasks import gamedata_process_fio_webhook
from pydantic import TypeAdapter, ValidationError as PydanticValidationError
from rest_framework import exceptions, mixins, serializers, status, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import NotFound, ValidationError
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.views import APIView
from user.auth_apikey import OptionalAPIKeyAuthentication
from user.models import GlobalConfigWebhook, User, WebhookSenderChoices

logger = structlog.get_logger(__name__)


# Public game data views skip authentication (authentication_classes = []): an expired or
# invalid Authorization header is ignored instead of answered with 401, and no user is loaded.
class GameRecipeViewSet(viewsets.GenericViewSet, mixins.ListModelMixin):
    queryset = GameRecipe.objects.prefetch_related('inputs', 'outputs')
    serializer_class = GameRecipeSerializer
    permission_classes = [AllowAny]
    authentication_classes = []

    @extend_schema(auth=[], summary='List all recipes')
    def list(self, request, *args, **kwargs):
        def fetch_data() -> Any:
            return self.get_serializer(self.get_queryset(), many=True).data

        return CacheManager.respond(request, RECIPES, 'list', build=fetch_data)


class GameMaterialViewSet(viewsets.GenericViewSet, mixins.ListModelMixin):
    queryset = GameMaterial.objects.all()
    serializer_class = GameMaterialSerializer
    permission_classes = [AllowAny]
    authentication_classes = []

    @extend_schema(auth=[], summary='List all materials')
    def list(self, request, *args, **kwargs):
        def fetch_data() -> Any:
            return self.get_serializer(self.get_queryset(), many=True).data

        return CacheManager.respond(request, MATERIALS, 'list', build=fetch_data)


class GameBuildingViewSet(viewsets.GenericViewSet, mixins.ListModelMixin):
    queryset = GameBuilding.objects.prefetch_related('costs')
    serializer_class = GameBuildingSerializer
    permission_classes = [AllowAny]
    authentication_classes = []

    @extend_schema(auth=[], summary='List all buildings')
    def list(self, request, *args, **kwargs):
        def fetch_data() -> Any:
            return self.get_serializer(self.get_queryset(), many=True).data

        return CacheManager.respond(request, BUILDINGS, 'list', build=fetch_data)


class GamePlanetViewSet(mixins.ListModelMixin, mixins.RetrieveModelMixin, viewsets.GenericViewSet):
    permission_classes = [AllowAny]
    authentication_classes = []
    serializer_class = GamePlanetSerializer
    lookup_field = 'planet_natural_id'

    @property
    def throttle_scope(self) -> str | None:
        # per IP (no authentication here), several times the busiest real IP-minute
        if self.action in ('search', 'search_single'):
            return 'planet_search'
        if self.action in ('list', 'search_index'):
            return 'planet_list'
        return None

    def get_queryset(self) -> QuerySet[GamePlanet]:
        # built per request: the active cogc subquery compares against the current time
        return queryset_gameplanet()

    def _build_planets(self, missing: list[str]) -> dict[str, object]:
        planets = list(self.get_queryset().filter(planet_natural_id__in=missing))
        return {
            planet.planet_natural_id: data
            for planet, data in zip(planets, self.get_serializer(planets, many=True).data, strict=True)
        }

    def _respond_planets(self, request: Request, planet_natural_ids: list[str]) -> HttpResponse:
        # the same entries as retrieve, so a planet is cached once for every endpoint that returns it
        return CacheManager.respond_many(request, PLANET, 'retrieve', planet_natural_ids, self._build_planets)

    @extend_schema(auth=[], summary='List all planets')
    def list(self, request, *args, **kwargs):
        # warmed by gamedata_warm_planet_caches
        return CacheManager.respond(request, PLANET_LIST, 'list', build=build_planet_list)

    @extend_schema(
        auth=[],
        responses=PlanetSearchIndexSerializer(many=True),
        summary='Slim index of all planets for the client-side planet search',
    )
    def search_index(self, request, *args, **kwargs):
        # warmed by gamedata_warm_planet_caches
        return CacheManager.respond(request, PLANET_SEARCH_INDEX, 'index', build=build_planet_search_index)

    @extend_schema(auth=[], summary='Fetch a single planet by its Planet Natural Id')
    def retrieve(self, request, *args, **kwargs):
        planet_natural_id: str = cast(str, kwargs.get('planet_natural_id'))

        def fetch_data() -> Any:
            planet = get_object_or_404(self.get_queryset(), planet_natural_id=planet_natural_id)
            return self.get_serializer(planet).data

        return CacheManager.respond(request, PLANET, 'retrieve', build=fetch_data, scope=planet_natural_id)

    @extend_schema(
        auth=[],
        summary='Search a single planet by its Planet Natural Id or Name',
        responses=GamePlanetSerializer(many=True),
        operation_id='data_planets_retrieve',
    )
    def search_single(self, request, *args, **kwargs):
        search_term: str = cast(str, kwargs.get('search_term'))

        if not search_term or len(search_term.strip()) < 3:
            raise ValidationError({'search_term': 'Search term must be at least 3 characters long.'})

        return self._respond_planets(request, GamePlanetSearchService.search_by_term(search_term))

    @extend_schema(
        auth=[],
        summary='Fetch multiple planets by their Planet Natural Ids',
        request=OpenApiRequest(PLANET_IDS_SCHEMA),
        responses=GamePlanetSerializer(many=True),
    )
    def multiple(self, request: Request):
        serializer = PlanetIdsSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        return self._respond_planets(request, list(dict.fromkeys(serializer.validated_data)))

    @extend_schema(
        auth=[],
        request=PlanetSearchSerializer,
        responses=GamePlanetSerializer(many=True),
        summary='Search for planets by various parameters',
    )
    def search(self, request: Request):
        serializer = PlanetSearchSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        return self._respond_planets(request, GamePlanetSearchService.search(serializer.validated_data))

    @extend_schema(
        auth=[],
        responses=GamePlanetInfrastructureReportSerializer,
        summary='Get planets latest population report',
    )
    def latest_popr(self, request, planet_natural_id: str):

        def fetch_data():
            planet = get_object_or_404(GamePlanet, planet_natural_id=planet_natural_id)
            latest_report = planet.popr_reports.all().first()

            if not latest_report:
                raise NotFound('No infrastructure reports found for this planet')

            return GamePlanetInfrastructureReportSerializer(latest_report).data

        return CacheManager.respond(request, PLANET, 'popr', build=fetch_data, scope=planet_natural_id)

    @extend_schema(
        auth=[],
        summary='Fetch the latest population reports of multiple planets by their Planet Natural Ids',
        request=OpenApiRequest(PLANET_IDS_SCHEMA),
        responses=GamePlanetInfrastructureReportSerializer(many=True),
    )
    def multiple_popr(self, request: Request):
        serializer = PlanetIdsSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        def build_many(missing: list[str]) -> dict[str, object]:
            latest = GamePlanetInfrastructureReport.objects.filter(planet=OuterRef('planet')).order_by(
                '-simulation_period'
            )
            reports = GamePlanetInfrastructureReport.objects.filter(
                planet__planet_natural_id__in=missing, pk=Subquery(latest.values('pk')[:1])
            ).select_related('planet')
            data = GamePlanetInfrastructureReportSerializer(reports, many=True).data
            return {report['planet_natural_id']: report for report in data}

        # the same entries as latest_popr, so a planet is cached once for both endpoints
        planet_natural_ids = list(dict.fromkeys(serializer.validated_data))
        return CacheManager.respond_many(request, PLANET, 'popr', planet_natural_ids, build_many)


class GameExchangeViewSet(viewsets.GenericViewSet, mixins.ListModelMixin):
    serializer_class = GameExchangeSerializer
    permission_classes = [AllowAny]
    authentication_classes = []

    @extend_schema(auth=[], summary='List all exchanges')
    def list(self, request, *args, **kwargs):

        fmt = getattr(request.accepted_renderer, 'format', 'json')

        def fetch_data():
            target_exchanges = ['AI1', 'NC1', 'CI1', 'IC1', 'CI2', 'NC2', 'UNIVERSE']
            two_days_ago = timezone.now().date() - timedelta(days=2)

            qs = (
                GameExchangeAnalytics.objects.filter(exchange_code__in=target_exchanges)
                .annotate(
                    ticker_id=Concat(F('ticker'), Value('.'), F('exchange_code'), output_field=CharField()),
                    exchange_status=Case(
                        When(calendar_date__lt=two_days_ago, then=Value('STALE')),
                        When(Q(vwap_7d__gt=0) & Q(avg_traded_7d__gt=0), then=Value('ACTIVE')),
                        default=Value('INACTIVE'),
                        output_field=CharField(),
                    ),
                )
                .order_by('ticker', 'exchange_code', '-date_epoch')
            )

            if connection.vendor == 'postgresql':
                qs = qs.distinct('ticker', 'exchange_code')

            analytics_list = list(
                qs.values(
                    'ticker',
                    'exchange_code',
                    'date_epoch',
                    'calendar_date',
                    'traded_daily',
                    'vwap_daily',
                    'sum_traded_7d',
                    'avg_traded_7d',
                    'vwap_7d',
                    'sum_traded_30d',
                    'avg_traded_30d',
                    'vwap_30d',
                    'ticker_id',
                    'exchange_status',
                )
            )

            live_exchanges = ['AI1', 'NC1', 'CI1', 'IC1', 'CI2', 'NC2']
            live_data = GameExchange.objects.filter(exchange_code__in=live_exchanges).values(
                'ticker', 'exchange_code', 'ask', 'bid', 'supply', 'demand'
            )

            live_map = {}
            for item in live_data:
                t = item['ticker']
                ec = item['exchange_code']
                if t not in live_map:
                    live_map[t] = {}
                live_map[t][ec] = item

            for row in analytics_list:
                ticker = row['ticker']
                exchange_code = row['exchange_code']
                ticker_live_data = live_map.get(ticker, {})

                ext = ticker_live_data.get(exchange_code, {})
                row['ask'] = ext.get('ask') or 0.0
                row['bid'] = ext.get('bid') or 0.0
                row['supply'] = ext.get('supply') or 0.0
                row['demand'] = ext.get('demand') or 0.0

            return analytics_list

        csv_header = self.get_renderer_context().get('header')
        return CacheManager.respond(request, EXCHANGES, 'list', build=fetch_data, fmt=fmt, csv_header=csv_header)


@extend_schema(
    tags=['data : csv'],
    summary='List all exchanges (CSV)',
    responses={
        (200, 'text/csv'): OpenApiTypes.STR,
    },
    examples=[
        OpenApiExample(
            'CSV Example',
            summary='Example of the CSV output',
            value=(
                'ticker,exchange_code,ticker_id,date_epoch,calendar_date,exchange_status,vwap_daily,vwap_7d,vwap_30d,'
                'traded_daily,sum_traded_7d,sum_traded_30d,avg_traded_7d,avg_traded_30d,ask,bid,supply,demand\n'
                'AAR,AI1,AAR.AI1,1772323200000,2026-03-01,ACTIVE,0.0,16100.0,16077.0,0.0,16.0,200.0,'
                '2.6666666666666665,11.764705882352942,500,200,5,42\n'
                'BBH,NC1,BBH.NC1,1772323200000,2026-03-01,ACTIVE,2900.0,2891.514476614699,2215.1506948034653,63.0,'
                '898.0,63831.0,128.28571428571428,2127.7,500,200,5,42\n'
                'OVE,AI1,OVE.AI1,1772323200000,2026-03-01,ACTIVE,128.66921119592877,128.372457796092,'
                '127.6020758545341,1572.0,7523.0,51256.0,1074.7142857142858,1708.5333333333333,500,200,5,42\n'
            ),
            media_type='text/csv',
        )
    ],
)
class GameExchangeCSVViewSet(GameExchangeViewSet):
    renderer_classes = [SafeCSVRenderer]

    header = [
        'ticker',
        'exchange_code',
        'ticker_id',
        'date_epoch',
        'calendar_date',
        'exchange_status',
        'vwap_daily',
        'vwap_7d',
        'vwap_30d',
        'traded_daily',
        'sum_traded_7d',
        'sum_traded_30d',
        'avg_traded_7d',
        'avg_traded_30d',
        'ask',
        'bid',
        'supply',
        'demand',
    ]

    # override viewsets header order with header variable
    def get_renderer_context(self):
        context = super().get_renderer_context()
        context['header'] = self.header
        return context


class GameStorageViewSet(viewsets.GenericViewSet, mixins.RetrieveModelMixin):
    serializer_class = GameStorageSerializer
    permission_classes = [IsAuthenticated]
    # shared by data/storage/, rows/ and csv/
    throttle_scope = 'fio_storage'

    @staticmethod
    def load_storage(user: User) -> dict:
        """The user's validated FIO sites and storages, with the site map from storage ids to location names."""
        data_object = GameFIOPlayerData.objects.filter(user=user).first()

        # user must have data, rows without a successful refresh keep the {} model default
        if not data_object or not data_object.storage_data:
            raise NotFound(detail='No storage data available.')

        # validate schemas of stored data
        try:
            sites_data = TypeAdapter(list[FIOUserSiteSchema]).validate_python(data_object.site_data)
            storage_data = TypeAdapter(list[FIOUserStorageSchema]).validate_python(data_object.storage_data)
            warehouse_data = TypeAdapter(list[FIOUserSiteWarehouseSchema]).validate_python(data_object.warehouse_data)
            ship_data = TypeAdapter(list[FIOUserShipSiteSchema]).validate_python(data_object.ship_data)
        except PydanticValidationError as err:
            raise exceptions.ValidationError(detail=err.errors()) from err

        return {
            'site_map': dict(item.map_entry for item in chain(sites_data, warehouse_data, ship_data)),
            'pydantic_sites_data': sites_data,
            'pydantic_storage_data': storage_data,
            'last_modified': storage_data[0].Timestamp if storage_data else None,
        }

    @extend_schema(summary='Retrieve users storage data')
    def retrieve(self, request, *ars, **kwargs):
        def fetch_data():
            return self.get_serializer(self.load_storage(request.user)).data

        return CacheManager.respond(request, STORAGE, 'retrieve', build=fetch_data, scope=request.user.id)


class GameStorageRowsViewSet(viewsets.GenericViewSet):
    """data/storage/ as one row per material and storage, for sheets and scripts."""

    permission_classes = [IsAuthenticated]
    # shared by data/storage/, rows/ and csv/
    throttle_scope = 'fio_storage'

    header = ['location', 'storage_type', 'storage_name', 'ticker', 'amount', 'updated_at']
    # the storages data/storage/ returns, and the id each is located by there (GameStorageSerializer)
    LOCATION_ID = {'STORE': 'AddressableId', 'WAREHOUSE_STORE': 'StorageId', 'SHIP_STORE': 'StorageId'}

    def _respond(self, request, fmt: str) -> HttpResponse:
        def fetch_data():
            storage = GameStorageViewSet.load_storage(request.user)
            site_map: dict[str, str] = storage['site_map']
            rows = [
                {
                    'location': site_map.get(getattr(store, self.LOCATION_ID[store.Type])),
                    'storage_type': store.Type,
                    'storage_name': store.Name,
                    'ticker': item.MaterialTicker,
                    'amount': item.MaterialAmount,
                    'updated_at': store.Timestamp.isoformat(),
                }
                for store in storage['pydantic_storage_data']
                if store.Type in self.LOCATION_ID
                for item in store.StorageItems
                # no ticker: blocked contract materials, dropped as in to_game_storage_dict
                if item.MaterialTicker is not None
            ]
            return rows if fmt == 'csv' else {'rows': rows}

        return CacheManager.respond(
            request,
            STORAGE,
            'rows',
            build=fetch_data,
            scope=request.user.id,
            fmt=fmt,
            csv_header=self.header if fmt == 'csv' else None,
        )

    @extend_schema(
        summary='Retrieve users storage data as rows',
        description='One row per material in each FIO storage (planet bases, warehouses, ships).',
        responses={
            200: inline_serializer(
                name='GameStorageRows',
                fields={
                    'rows': serializers.ListField(
                        child=inline_serializer(
                            name='GameStorageRow',
                            fields={
                                'location': serializers.CharField(allow_null=True),
                                'storage_type': serializers.CharField(),
                                'storage_name': serializers.CharField(allow_null=True),
                                'ticker': serializers.CharField(),
                                'amount': serializers.IntegerField(),
                                'updated_at': serializers.DateTimeField(),
                            },
                        )
                    )
                },
            )
        },
    )
    def rows(self, request, *args, **kwargs) -> HttpResponse:
        return self._respond(request, 'json')

    @extend_schema(
        tags=['data : csv'],
        summary='Retrieve users storage data (CSV)',
        description='One row per material in each FIO storage (planet bases, warehouses, ships).',
        responses={(200, 'text/csv'): OpenApiTypes.STR},
        examples=[
            OpenApiExample(
                'CSV Example',
                value=(
                    'location,storage_type,storage_name,ticker,amount,updated_at\n'
                    'OT-580b,STORE,,RAT,1200,2026-10-16T08:01:12+00:00\n'
                    'ANT,WAREHOUSE_STORE,,DW,4000,2026-10-16T08:01:12+00:00\n'
                ),
                media_type='text/csv',
            )
        ],
    )
    def csv(self, request, *args, **kwargs) -> HttpResponse:
        return self._respond(request, 'csv')


CXPC_FIELDS = ['ticker', 'exchange_code', 'date_epoch', 'open_p', 'close_p', 'high_p', 'low_p', 'volume', 'traded']

CXPC_TICKER_DESCRIPTION = (
    "One ticker's full history. For many tickers, use `/data/cxpc/daily/` (every ticker's daily bars in one "
    'request). Limited to 120 requests per minute per IP across both per-ticker routes, per user instead when the '
    'request carries a valid API key.'
)
CXPC_DAILY_DESCRIPTION = (
    "Every ticker's daily bars of a range of UTC days, ordered by date_epoch, exchange_code, ticker. Give either "
    '`days` (the last N days up to today) or `since` (and optionally `until`, default today). At most 31 days with '
    '`exchange`, 7 days without. Limited to 30 requests per minute per IP (per user with a valid API key), JSON and '
    'CSV together; one request per '
    'exchange is all a daily refresh needs.\n\n'
    'Google Sheets: `=IMPORTDATA("https://api.prunplanner.org/data/cxpc/daily/csv/?days=7&exchange=AI1")`\n\n'
    'curl: `curl "https://api.prunplanner.org/data/cxpc/daily/?since=2026-10-01&until=2026-10-07"`'
)
CXPC_ROW = inline_serializer(
    name='CXPCDailyRow',
    fields={
        'ticker': serializers.CharField(),
        'exchange_code': serializers.CharField(),
        'date_epoch': serializers.IntegerField(),
        **{field: serializers.FloatField() for field in CXPC_FIELDS[3:]},
    },
)


class ExchangeCXPCViewSet(viewsets.ReadOnlyModelViewSet):
    ALLOWED_EXCHANGES = CXPC_EXCHANGES

    queryset = GameExchangeCXPC.objects.all()
    permission_classes = [AllowAny]
    # a valid API key counts the request per user instead of per IP (one budget per user behind a shared IP,
    # such as the MCP server); a bad key stays anonymous, never a 401
    authentication_classes = [OptionalAPIKeyAuthentication]

    @property
    def throttle_scope(self) -> str | None:
        # per IP, or per user with an API key: a script walking every ticker hits it, Market Exploration never does
        if self.action in ('cxpc_ticker_data', 'cxpc_exchange_data'):
            return 'cxpc_ticker'
        if self.action in ('cxpc_daily', 'cxpc_daily_csv'):
            return 'cxpc_daily'
        if self.action == 'cxpc_sparklines':
            return 'cxpc_spark'
        return None

    def _get_cxpc_response(self, ticker, exchange_code=None):
        def fetch_data():
            qs = self.get_queryset().filter(ticker=ticker)
            if exchange_code:
                qs = qs.filter(exchange_code=exchange_code)
            else:
                qs = qs.filter(exchange_code__in=self.ALLOWED_EXCHANGES)

            return list(qs.order_by('-date_epoch').values(*CXPC_FIELDS))

        return CacheManager.respond(self.request, CXPC, 'market-data', ticker, exchange_code, build=fetch_data)

    @extend_schema(
        auth=[],
        summary='Get ticker CXPC data (All Exchanges)',
        description=CXPC_TICKER_DESCRIPTION,
        operation_id='exchange_cxpc_all',
        responses={200: GameExchangeCXPCSerializer(many=True)},
    )
    @action(detail=False, url_path='market_data/(?P<ticker>[^/.]+)')
    def cxpc_ticker_data(self, request, ticker):
        return self._get_cxpc_response(ticker)

    @extend_schema(
        auth=[],
        summary='Get ticker CXPC data for specific Exchange',
        description=CXPC_TICKER_DESCRIPTION,
        operation_id='exchange_cxpc_specific',
        responses={200: GameExchangeCXPCSerializer(many=True)},
    )
    @action(detail=False, url_path='market_data/(?P<ticker>[^/.]+)/(?P<exchange_code>[^/.]+)')
    def cxpc_exchange_data(self, request, ticker, exchange_code):
        if exchange_code not in self.ALLOWED_EXCHANGES:
            return Response(
                {'error': f'Invalid exchange code. Supported: {", ".join(self.ALLOWED_EXCHANGES)}'},
                status=status.HTTP_400_BAD_REQUEST,
            )
        return self._get_cxpc_response(ticker, exchange_code)

    def _daily_respond(self, request, fmt: str) -> HttpResponse:
        query = CXPCDailyQuerySerializer(data=request.query_params)
        query.is_valid(raise_exception=True)
        since: date = query.validated_data['since']
        until: date = query.validated_data['until']
        exchange: str | None = query.validated_data['exchange']
        since_epoch = CXPCDailyQuerySerializer.epoch(since)
        until_epoch = CXPCDailyQuerySerializer.epoch(until)

        def fetch_data() -> list[dict] | dict:
            rows = list(
                GameExchangeCXPC.objects.filter(
                    exchange_code__in=[exchange] if exchange else self.ALLOWED_EXCHANGES,
                    date_epoch__gte=since_epoch,
                    date_epoch__lt=until_epoch + DAY_MS,
                )
                .order_by('date_epoch', 'exchange_code', 'ticker')
                .values(*CXPC_FIELDS)
            )
            if fmt == 'csv':
                return rows
            return {'since': since.isoformat(), 'until': until.isoformat(), 'exchange': exchange, 'rows': rows}

        # the key holds the day, so a range ending today starts a new entry tomorrow; CXPC refreshes invalidate it
        return CacheManager.respond(
            request,
            CXPC,
            'daily',
            exchange,
            since_epoch,
            until_epoch,
            utc_today_epoch(),
            build=fetch_data,
            fmt=fmt,
            csv_header=CXPC_FIELDS if fmt == 'csv' else None,
        )

    @extend_schema(
        auth=[],
        summary="Get every ticker's daily CXPC data for a range of days",
        description=CXPC_DAILY_DESCRIPTION,
        operation_id='exchange_cxpc_daily',
        parameters=[CXPCDailyQuerySerializer],
        responses={
            200: inline_serializer(
                name='CXPCDaily',
                fields={
                    'since': serializers.DateField(),
                    'until': serializers.DateField(),
                    'exchange': serializers.CharField(allow_null=True),
                    'rows': serializers.ListField(child=CXPC_ROW),
                },
            )
        },
    )
    def cxpc_daily(self, request) -> HttpResponse:
        return self._daily_respond(request, 'json')

    @extend_schema(
        auth=[],
        tags=['data : csv'],
        summary="Get every ticker's daily CXPC data for a range of days (CSV)",
        description=CXPC_DAILY_DESCRIPTION,
        operation_id='exchange_cxpc_daily_csv',
        parameters=[CXPCDailyQuerySerializer],
        responses={(200, 'text/csv'): OpenApiTypes.STR},
        examples=[
            OpenApiExample(
                'CSV Example',
                value=(
                    'ticker,exchange_code,date_epoch,open_p,close_p,high_p,low_p,volume,traded\n'
                    'DW,AI1,1793145600000,72.0,73.5,74.0,71.0,147000.0,2000.0\n'
                    'RAT,AI1,1793145600000,58.0,58.0,59.0,57.5,290000.0,5000.0\n'
                ),
                media_type='text/csv',
            )
        ],
    )
    def cxpc_daily_csv(self, request) -> HttpResponse:
        return self._daily_respond(request, 'csv')

    @extend_schema(
        auth=[],
        summary='Get VWAP sparklines of every ticker for an Exchange: daily up to today, or VWAP 7D up to yesterday',
        operation_id='exchange_cxpc_sparklines',
        parameters=[CXPCSparklinesQuerySerializer],
        responses={200: CXPCSparklinesSerializer},
    )
    @action(detail=False, url_path='spark/(?P<exchange_code>[^/.]+)')
    def cxpc_sparklines(self, request, exchange_code):
        if exchange_code not in self.ALLOWED_EXCHANGES:
            return Response(
                {'error': f'Invalid exchange code. Supported: {", ".join(self.ALLOWED_EXCHANGES)}'},
                status=status.HTTP_400_BAD_REQUEST,
            )
        query = CXPCSparklinesQuerySerializer(data=request.query_params)
        query.is_valid(raise_exception=True)
        days: int = query.validated_data['days']
        metric = query.validated_data['metric']
        tickers: list[str] | None = query.validated_data.get('tickers')
        # the key holds the day, so a new day starts a new entry; CXPC refreshes invalidate the namespace
        today_epoch = utc_today_epoch()

        return CacheManager.respond(
            request,
            CXPC,
            # v2: vwap_7d ends on yesterday; drops entries built when it ended on today
            'sparklines-v2',
            exchange_code,
            days,
            today_epoch,
            metric,
            None if tickers is None else ','.join(tickers),
            build=lambda: {
                'exchange': exchange_code,
                'days': days,
                'series': build_sparklines(exchange_code, days, today_epoch, metric, tickers),
            },
        )

    @extend_schema(
        auth=[],
        summary='Get the public market summary: turnover, VWAP 7D indices and one row per traded material',
        operation_id='market_summary',
        responses={200: MarketSummarySerializer},
    )
    @action(detail=False, url_path='market/summary')
    def market_summary(self, request):
        # warmed by gamedata_warm_market_summary after each CXPC refresh; a new day starts a new entry
        today_epoch = utc_today_epoch()
        return CacheManager.respond(
            request, CXPC, MARKET_SUMMARY_ENDPOINT, today_epoch, build=lambda: build_market_summary(today_epoch)
        )


class FIOWebhookIngest(APIView):
    permission_classes = [AllowAny]
    throttle_scope = 'webhook_inbound'

    @extend_schema(
        auth=[],
        summary='Webhook Ingest',
        operation_id='webhook_ingest',
        request={'application/json': {}},
        responses={
            202: OpenApiResponse(description='Payload accepted and queued for processing'),
            400: OpenApiResponse(description='Invalid JSON structure received'),
            404: OpenApiResponse(description='Invalid or revoked webhook token'),
        },
    )
    def post(self, request, token):
        config = get_object_or_404(GlobalConfigWebhook, path=token, is_active=True, sender=WebhookSenderChoices.FIOAPI)

        # pydantic validation
        try:
            FIOWebhookRootSchema.model_validate(request.data)
        except Exception as err:
            logger.warning('fio_webhook_ingest_failed', error=str(err))
            return Response(status=400)

        # update webhook config stats
        GlobalConfigWebhook.objects.filter(pk=config.pk).update(
            total_calls=F('total_calls') + 1, last_received_at=timezone.now()
        )

        # handoff to celery
        gamedata_process_fio_webhook.delay(request.data)

        return Response(status=202)
