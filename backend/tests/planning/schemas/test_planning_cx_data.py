import pytest
from planning.schemas.planning_cx_data import CXExchangePreference_Legacy, CXExchangeTickerPreferences_V1
from pydantic import ValidationError


def test_rejects_empty_ticker() -> None:
    with pytest.raises(ValidationError):
        CXExchangeTickerPreferences_V1.model_validate({'ticker_empire': [{'ticker': '', 'type': 'BUY', 'value': 1}]})


def test_accepts_ticker() -> None:
    data = CXExchangeTickerPreferences_V1.model_validate(
        {'ticker_empire': [{'ticker': 'DW', 'type': 'BUY', 'value': 1}]}
    )

    assert data.ticker_empire[0].ticker == 'DW'


@pytest.mark.parametrize('value', ['nan', 'inf', '-Infinity', float('nan')])
def test_rejects_non_finite_value(value: object) -> None:
    with pytest.raises(ValidationError):
        CXExchangeTickerPreferences_V1.model_validate(
            {'ticker_empire': [{'ticker': 'DW', 'type': 'BUY', 'value': value}]}
        )


@pytest.mark.parametrize('exchange', [f'{e}_{b}' for e in ['CI2', 'NC2'] for b in ['7D', '30D', 'ASK', 'BID']])
def test_accepts_ci2_nc2_exchanges(exchange: str) -> None:
    data = CXExchangeTickerPreferences_V1.model_validate({'cx_empire': [{'type': 'BOTH', 'exchange': exchange}]})

    assert data.cx_empire[0].exchange == exchange


@pytest.mark.parametrize(
    ('legacy', 'expected'),
    [
        ('PP7D_CI2', 'CI2_7D'),
        ('PP30D_NC2', 'NC2_30D'),
        ('PP7D_AI1', 'AI1_7D'),
        ('CI2_AVG', 'CI2_7D'),
        ('NC2_BUY', 'NC2_7D'),
        ('IC1_AVG', 'IC1_7D'),
    ],
)
def test_legacy_remap_keeps_ci2_nc2(legacy: str, expected: str) -> None:
    assert CXExchangePreference_Legacy.model_validate({'type': 'BOTH', 'exchange': legacy}).exchange == expected
