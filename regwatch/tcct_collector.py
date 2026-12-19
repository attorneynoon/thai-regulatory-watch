"""Complete TCCT API listings, applied atomically without resetting old history."""
from copy import deepcopy
import re
from urllib.parse import urlsplit

from .engine import apply_observations, item_identity, set_health, source_state
from .models import digest
from .registry import allowed_url
from .tcct_api import (ENDPOINT, LISTING_URLS, MIGRATION_VERSION, MAX_LIVE_PAGES,
                       parse_page, qualify_page_set, request_payload)
from .transport import AccessBlocked, Transport


def candidate(source, record, response_hash):
    """A listing link is honest provenance, never an invented article permalink."""
    pdfs = [download for download in record['downloads']
            if download['file_extension'].lower().lstrip('.') == 'pdf'
            or download['file_type'].lower() == 'application/pdf']
    document = allowed_url(pdfs[0]['fileUrl'], source['allowed_hosts']) if pdfs else None
    document_only = document and not (record['body_text'] or record['description_text'] or record['reference_links'])
    metadata = deepcopy(record)
    metadata.update(detail_url=None, link_role='document' if document_only else 'listing',
                    attachment_coverage='primary PDF only; all listed files retained as metadata')
    row = {
        'url': document if document_only else source['url'],
        'title': record['title'], 'tcct_record_id': record['id'],
        'summary': (record['description_text'] or record['body_text'])[:600] or None,
        'published_at': None, 'publication_date_raw': None, 'modified_at': None,
        'document_url': document, 'document_id': record['document_number'] or None,
        'selected_text_sha256': record['content_sha256'], 'source_metadata': metadata,
        'source_response_sha256': response_hash,
        'pinpoint': 'TCCT contents API record ' + record['id'],
    }
    item_identity(source, row)
    return row


def _legacy_404(observation):
    """Known retired carrier only; preserve failure and original URL."""
    url = urlsplit(observation.get('document_url') or '')
    return (url.scheme == 'https' and url.netloc == 'www.tcct.or.th'
            and url.path.startswith('/assets/portals/1/files/')
            and 'HTTP 404' in (observation.get('asset', {}).get('last_error') or ''))


def _cms_attachment(url):
    parsed = urlsplit(url or '')
    return parsed.hostname == 'api.tcct.or.th' and parsed.path.startswith('/upload/')


def _public_primary_urls(current):
    """Require current affirmative visibility; conflicting metadata fails closed."""
    flags = {}
    for row in current.values():
        for download in (row.get('source_metadata') or {}).get('downloads', []):
            if not isinstance(download, dict):
                continue
            url = download.get('fileUrl')
            if isinstance(url, str):
                flags.setdefault(url, []).append(download.get('isPublic') is True)
    return {row['document_url'] for row in current.values()
            if _cms_attachment(row.get('document_url'))
            and flags.get(row['document_url']) and all(flags[row['document_url']])}


def _attachment_guard(initial, public_urls):
    """Check each content URL before requesting it; CMS requests stay exact."""
    def authorized(url):
        if _cms_attachment(initial):
            return url == initial and url in public_urls
        return not _cms_attachment(url) or url in public_urls
    return authorized


def _migration_candidate(old, current, observations, source):
    """Only current listing members with a prior same-URL, same-scope digest."""
    expected = old.get('attachment_sha256') or ''
    if not re.fullmatch(r'[0-9a-f]{64}', expected):
        return None
    candidates = set()
    public_urls = _public_primary_urls(current)
    for ident, row in current.items():
        prior = observations.get(ident, {})
        target = row.get('document_url') or ''
        u = urlsplit(target)
        asset = prior.get('asset', {})
        if (target in public_urls
                and prior.get('source_id') == source['id']
                and prior.get('document_url') == target
                and prior.get('attachment_sha256') == expected
                and asset.get('last_check_at') and not asset.get('last_error')
                and u.scheme == 'https' and u.netloc == 'api.tcct.or.th'
                and 'api.tcct.or.th' in source['allowed_hosts']
                and re.fullmatch(r'/upload/[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}', u.path)
                and not u.query and not u.fragment):
            candidates.add(target)
    return next(iter(candidates)) if len(candidates) == 1 else None


def _check_assets(state, source, rows, now, transport):
    """Budgeted primary-PDF checks include retained records absent from a scan."""
    from .collector import age_days
    observations = source_state(state, source['id'])['observations']
    current = {item_identity(source, row): row for row in rows}
    public_urls = _public_primary_urls(current)
    assets = dict(current)
    fields = ('title', 'summary', 'published_at', 'publication_date_raw', 'modified_at',
              'selected_text_sha256', 'document_url', 'document_id', 'tcct_record_id', 'source_metadata')
    for ident, old in observations.items():
        if old.get('document_url') and ident not in assets:
            assets[ident] = {key: deepcopy(old[key]) for key in fields if key in old}
            assets[ident]['url'] = old['canonical_url']
    due, held, authorization_errors = [], 0, []
    for ident, row in assets.items():
        old = observations.get(ident, {})
        asset = old.get('asset', {}) if old.get('document_url') == row.get('document_url') else {}
        if _cms_attachment(row.get('document_url')) and (
                ident not in current or row['document_url'] not in public_urls):
            # Stale or private attachment metadata is not authorization.
            # Preserve prior error/digest; do not spend a network budget slot.
            held += 1
            authorization_errors.append('CMS attachment public visibility not verified')
            continue
        if ident not in current and _legacy_404(old):
            # Do not keep probing a retired URL. One bounded candidate attempt
            # per distinct target+digest; failures remain visible in health.
            target = _migration_candidate(old, current, observations, source)
            prior_attempt = asset.get('migration_attempt', {})
            if not target or (prior_attempt.get('cms_url') == target
                              and prior_attempt.get('expected_sha256') == old.get('attachment_sha256')):
                held += 1
                continue
            due.append((asset.get('last_attempt_at') or '', ident, row, old, asset, target))
        elif row.get('document_url') and age_days(asset.get('last_check_at'), now) >= 1:
            due.append((asset.get('last_attempt_at') or '', ident, row, old, asset, None))
    due.sort(key=lambda value: (value[0], value[1]))
    errors, extras = authorization_errors, []
    budget = source.get('asset_budget', 2)
    selected = due[:budget]
    # Keep current listing and retained historical checks in separate lanes.
    # Preserve oldest-first within each lane and never increase the budget.
    if budget >= 2:
        active_due = next((entry for entry in due if entry[1] in current), None)
        retained_due = next((entry for entry in due if entry[1] not in current), None)
        if active_due is not None and retained_due is not None:
            reserved = {active_due[1], retained_due[1]}
            selected = [active_due, retained_due]
            selected.extend(entry for entry in due if entry[1] not in reserved)
            selected = selected[:budget]
    for _, ident, row, old, asset, target in selected:
        next_asset = {**asset, 'last_attempt_at': now}
        if target:
            # A carrier-byte receipt is not publication lineage or issuer
            # recovery. Keep last_error, last_check_at and original fingerprint.
            attempt = {'cms_url': target, 'legacy_url': old['document_url'],
                       'expected_sha256': old['attachment_sha256'], 'attempted_at': now,
                       'publication_lineage': 'unresolved', 'status': 'unverified'}
            try:
                status, _, body, final = transport.fetch(target, headers={},
                    max_bytes=source.get('max_asset_bytes', 15_000_000),
                    content_url_guard=_attachment_guard(target, public_urls))
                if status != 200 or final != target or not body.lstrip().startswith(b'%PDF-'):
                    raise ValueError('Migration requires full PDF at exact CMS URL')
                actual = digest(body)
                if actual != old['attachment_sha256']:
                    raise ValueError('Migration candidate digest mismatch')
                attempt.update(status='byte-match', actual_sha256=actual, byte_count=len(body))
            except Exception as exc:
                attempt.update(status='failed', error=str(exc)[:250])
            next_asset['migration_attempt'] = attempt
            row['asset'] = next_asset
            extras.append((ident, row, old))
            continue
        try:
            validators = {}
            same_document = old.get('document_url') == row['document_url']
            if same_document and age_days(asset.get('last_download_at'), now) < 7 and old.get('attachment_sha256'):
                if asset.get('etag'):
                    validators['If-None-Match'] = asset['etag']
                if asset.get('last_modified'):
                    validators['If-Modified-Since'] = asset['last_modified']
            status, headers, body, final = transport.fetch(row['document_url'], headers=validators,
                max_bytes=source.get('max_asset_bytes', 15_000_000),
                content_url_guard=_attachment_guard(row['document_url'], public_urls))
            if status == 304:
                if not same_document or not old.get('attachment_sha256'):
                    raise ValueError('304 without prior fingerprint for this document')
                row['attachment_sha256'] = old['attachment_sha256']
            elif status == 200:
                if not body.lstrip().startswith(b'%PDF-'):
                    raise ValueError('Document is not a PDF')
                row['attachment_sha256'] = digest(body)
                next_asset.update(last_download_at=now, etag=headers.get('ETag'),
                                  last_modified=headers.get('Last-Modified'), final_url=final)
            else:
                raise ValueError('Unexpected document HTTP ' + str(status))
            next_asset.update(last_check_at=now, last_error=None)
        except Exception as exc:
            next_asset['last_error'] = str(exc)[:250]
            errors.append(str(exc)[:250])
        row['asset'] = next_asset
        if ident not in current:
            extras.append((ident, row, old))
    return extras, errors, len(due) + held, len(selected)


def collect_tcct(state, source, now, transport=None):
    ss = source_state(state, source['id'])
    ss['last_attempt_at'] = now
    try:
        key = source['tcct_category_key']
        if source.get('regulator_id') != 'tcct' or source['url'] != LISTING_URLS.get(key):
            raise ValueError('TCCT source must use its exact observed category listing')
        if source.get('tcct_migration_version') != MIGRATION_VERSION:
            raise ValueError('Unsupported TCCT migration version')
        max_pages, max_items = source.get('max_pages', 1), source.get('max_items', 100)
        if type(max_pages) is not int or not 1 <= max_pages <= MAX_LIVE_PAGES:
            raise ValueError('Invalid TCCT page bound')
        transport = transport or Transport(source['allowed_hosts'])
        captures, response_hashes = {}, {}

        def fetch_page(number):
            status, headers, body, final = transport.fetch(ENDPOINT,
                json_body=request_payload(key, number), max_bytes=source.get('max_response_bytes', 4_000_000))
            if status not in (200, 201) or final != ENDPOINT:
                raise ValueError('TCCT listing requires a full response at the exact endpoint')
            if headers.get('Content-Type', '').split(';')[0].strip().lower() != 'application/json':
                raise ValueError('TCCT listing requires application/json')
            parsed = parse_page(body, key, number)
            captures[number] = body
            response_hash = digest(body)
            for record in parsed['records']:
                response_hashes[record['id']] = response_hash
            return parsed

        first = fetch_page(1)
        total, page_count = first['meta']['total'], first['meta']['totalPages']
        if page_count > max_pages or total > max_items:
            raise ValueError('TCCT complete listing exceeds configured page/item bounds; previous inventory retained')
        for number in range(2, page_count + 1):
            fetch_page(number)
        report = qualify_page_set(key, captures)
        if not report['complete']:
            raise ValueError('TCCT incomplete listing: ' + '; '.join(report['errors']))
        if total < source.get('min_items', 1):
            raise ValueError('Suspicious empty/undersized parse; previous inventory retained')
        if ss.get('last_count', 0) >= 10 and total < ss['last_count'] * 0.5:
            raise ValueError('Suspicious count drop greater than 50%; previous inventory retained')
        rows = [candidate(source, record, response_hashes[record['id']]) for record in report['records']]
        extras, errors, due, checked = _check_assets(state, source, rows, now, transport)
        # No page or transition may partially apply rows, events or the marker.
        staged = deepcopy(state)
        apply_observations(staged, source, rows + [row for _, row, _ in extras], now,
                           mark_healthy=False, baseline_new=ss.get('tcct_migration_version') != MIGRATION_VERSION)
        staged_source = source_state(staged, source['id'])
        for ident, _, old in extras:
            staged_source['observations'][ident]['last_seen_at'] = old['last_seen_at']
            staged['items'][ident]['last_seen_at'] = max(
                staged['sources'][sid]['observations'][ident]['last_seen_at']
                for sid in staged['items'][ident]['source_ids'])
        staged_source.update(tcct_migration_version=MIGRATION_VERSION, last_count=total,
            listing_pages_checked=page_count, pagination_truncated=False, item_limit_reached=False,
            listing_complete=True, attachment_backlog=max(0, due - checked), attachment_checks=checked,
            tcct_listing_warnings=report['warnings'], tcct_download_count=report['download_count'])
        # An unchecked, unresolved error must not disappear from health
        # merely because a different attachment was checked in this batch.
        current_ids = {item_identity(source, row) for row in rows}
        unresolved = [(ident, observation['asset']['last_error'])
                      for ident, observation in staged_source['observations'].items()
                      if observation.get('document_url')
                      and observation.get('asset', {}).get('last_error')]
        active_errors = sum(ident in current_ids for ident, _ in unresolved)
        retained_errors = len(unresolved) - active_errors
        error_types = sorted(set(errors) | {error for _, error in unresolved})
        message = ('Attachment checks: current unresolved=' + str(active_errors)
                   + '; retained unresolved=' + str(retained_errors)
                   + '; ' + '; '.join(error_types)) if error_types else None
        set_health(staged, source, 'degraded' if error_types else 'healthy', now,
                   message[:350] if message else None)
        state.clear()
        state.update(staged)
    except Exception as exc:
        set_health(state, source, 'blocked' if isinstance(exc, AccessBlocked) else 'failed', now, str(exc)[:350])
    state['last_run_at'] = now
    return source_state(state, source['id'])
