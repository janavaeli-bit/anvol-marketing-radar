"""Bound Google Trends requests and retain successful comparisons in memory."""
import json
from datetime import datetime, timezone
from threading import RLock
from time import time
from math import ceil
from urllib.parse import urlencode


TRENDS_TIMEFRAME = 'today 3-m'


def trends_url(keywords, geo):
    if isinstance(geo, tuple):
        dates = ','.join([TRENDS_TIMEFRAME] * len(geo))
        query = ','.join(keywords * len(geo))
        geo = ','.join(geo)
    else:
        dates = TRENDS_TIMEFRAME
        query = ','.join(keywords)
    return 'https://trends.google.com/trends/explore?' + urlencode(
        {'date': dates, 'geo': geo, 'q': query})


def load_google_trends(keywords, geo):
    from pytrends.request import TrendReq
    # No automatic retries: repeated requests can prolong a provider rate limit.
    connector = TrendReq(hl='en-US', tz=0, timeout=(10, 25), retries=0)
    if isinstance(geo, tuple):
        # Build one comparison with a country per series and a common time window.
        # Use the country codes as column labels because every series has the same keyword.
        connector.kw_list = list(geo)
        connector.geo = ['']
        connector.token_payload = {
            'hl': connector.hl,
            'tz': connector.tz,
            'req': json.dumps({
                'comparisonItem': [
                    {'keyword': keywords[0], 'time': TRENDS_TIMEFRAME, 'geo': country}
                    for country in geo
                ],
                'category': 0,
                'property': '',
            }),
        }
        connector._tokens()
    else:
        connector.build_payload(list(keywords), timeframe=TRENDS_TIMEFRAME, geo=geo)
    frame = connector.interest_over_time()
    if frame is not None and 'isPartial' in frame:
        frame = frame.loc[~frame['isPartial'].fillna(False).astype(bool)].drop(columns='isPartial')
    return frame


class DemandStore:
    def __init__(self, loader=load_google_trends, clock=time):
        self.loader, self.clock = loader, clock
        self.lock = RLock()
        self.cache = {}
        self.next_request_at = 0
        self.last_error = None

    def get(self, keywords, geo, request=False):
        terms = tuple(sorted({str(k).strip() for k in keywords if str(k).strip()}))
        if not 1 <= len(terms) <= 5:
            raise ValueError('Select between one and five keywords.')
        if isinstance(geo, tuple) and len(terms) != 1:
            raise ValueError('Select one keyword for a country comparison.')
        key = (geo, terms)
        with self.lock:
            now = self.clock()
            stored = self.cache.get(key)
            fresh = stored is not None and now - stored[1] < 21600
            error = None
            if request and not fresh and now >= self.next_request_at:
                try:
                    frame = self.loader(terms, geo)
                    fetched = self.clock()
                    self.cache[key] = (frame.copy() if frame is not None else None, fetched)
                    if len(self.cache) > 128:
                        oldest = min(self.cache, key=lambda k: self.cache[k][1])
                        del self.cache[oldest]
                    self.next_request_at = fetched + 30
                    self.last_error = None
                    stored, fresh = self.cache[key], True
                except Exception as exc:
                    status = getattr(getattr(exc, 'response', None), 'status_code', None)
                    limited = status == 429 or '429' in str(exc)
                    error = ('Google Trends is temporarily limiting requests (429). '
                             'The app will pause new requests for 15 minutes.' if limited else
                             'Google Trends could not be reached. Please try again later.')
                    self.last_error = error
                    self.next_request_at = self.clock() + (900 if limited else 60)
            remaining = max(0, ceil(self.next_request_at - self.clock()))
            if not fresh and remaining:
                error = self.last_error or 'Please pause briefly between new comparisons.'
            frame, fetched = stored if stored is not None else (None, None)
            if stored is not None and self.clock() - fetched > 86400:
                frame, fetched = None, None
            return {'data': frame.copy() if frame is not None else None,
                    'fetched_at': datetime.fromtimestamp(fetched, timezone.utc).isoformat() if fetched is not None else None,
                    'stale': fetched is not None and not fresh,
                    'error': error, 'retry_seconds': remaining,
                    'url': trends_url(terms, geo)}
