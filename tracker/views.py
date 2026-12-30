import datetime
import json
import logging
import re

from django.conf import settings
from django.contrib.auth import get_user_model, login as auth_login
from django.contrib.auth.decorators import login_required
from django.contrib.auth.password_validation import validate_password
from django.contrib import messages
from django.core.validators import validate_email
from django.core.exceptions import ValidationError
from django.http import HttpResponseBadRequest, HttpResponseNotFound, JsonResponse
from django.shortcuts import redirect, render
from django.views.decorators.cache import never_cache
from django.views.decorators.csrf import ensure_csrf_cookie
from django.views.decorators.http import require_http_methods

from .models import ChatConversation, ChatMessage, ChatParticipant, ChatRead, Membership, PendingInvite, UserData

logger = logging.getLogger(__name__)

MAX_STATE_BYTES = 5 * 1024 * 1024  # 5 MB is plenty for thousands of bills

# Shown in Settings → App Customization so you can always tell which build of
# the app a browser is running. Bump on every change (minor for features,
# patch for fixes) — the user checks this to confirm they got an update.
BILLFLOW_VERSION = '2.3.0'


def _user_data(user):
    return UserData.objects.filter(user=user).first()


def _google_ready():
    app = settings.SOCIALACCOUNT_PROVIDERS.get('google', {}).get('APP', {})
    return bool(app.get('client_id')) and bool(app.get('secret'))


@login_required
@never_cache
@ensure_csrf_cookie
def home(request):
    """The BillFlow single-page app (requires a signed-in account).

    never_cache: the whole app (HTML with inline CSS/JS) is one document —
    a stale cached copy would show old features and old layout bugs."""
    owner, role = _resolve_active_page(request)
    ud = UserData.objects.filter(user=owner).first()
    state = ud.data if ud else None
    if state:
        # Escape "<" so a crafted bill name could never close the script tag.
        state_json = json.dumps(state, separators=(',', ':')).replace('<', '\\u003c')
    else:
        state_json = 'null'

    display = (request.user.get_full_name() or '').strip()
    if not display:
        display = request.user.email.split('@')[0] if request.user.email else request.user.username

    owner_name = ''
    if owner != request.user:
        owner_name = (owner.get_full_name() or '').strip() or owner.email or owner.username

    sharing = {
        'viewing_shared': owner != request.user,
        'owner_name': owner_name,
        'role': role,
        'readOnly': role == 'viewer',
        'is_admin': _is_admin_user(request.user),
        'my_pages': [
            {'id': 'mine', 'name': 'My BillFlow', 'active': owner == request.user},
        ] + [
            {'id': m.owner_id,
             'name': (m.owner.get_full_name() or '').strip() or m.owner.email or m.owner.username,
             'active': m.owner_id == owner.id}
            for m in Membership.objects.filter(member=request.user)
                                       .select_related('owner').order_by('created_at')
        ],
    }
    sharing_json = json.dumps(
        {'viewing_shared': sharing['viewing_shared'], 'owner_name': owner_name,
         'owner_id': owner.id, 'role': role, 'readOnly': sharing['readOnly'],
         'is_admin': sharing['is_admin']},
        separators=(',', ':')).replace('<', '\\u003c')

    return render(request, 'tracker/app.html', {
        'state_json': state_json,
        'sharing': sharing,
        'sharing_json': sharing_json,
        'display_name': display,
        'user_initial': (display[:1] or 'U').upper(),
        'google_ready': _google_ready(),
        'app_version': BILLFLOW_VERSION,
    })


@login_required
@require_http_methods(['GET', 'PUT'])
def api_state(request):
    """Read / replace the state document of the page currently being viewed."""
    owner, role = _resolve_active_page(request)

    if request.method == 'GET':
        ud = UserData.objects.filter(user=owner).first()
        return JsonResponse({'exists': ud is not None, 'data': ud.data if ud else None})

    if role == 'viewer':
        return JsonResponse({'error': 'This page is shared with you as view-only.'}, status=403)

    if len(request.body) > MAX_STATE_BYTES:
        return HttpResponseBadRequest('State payload too large')
    try:
        payload = json.loads(request.body.decode('utf-8'))
    except (ValueError, UnicodeDecodeError):
        return HttpResponseBadRequest('Invalid JSON')

    if not isinstance(payload, dict):
        return HttpResponseBadRequest('Expected a JSON object')
    bills = payload.get('bills')
    accounts = payload.get('accounts')
    if not isinstance(bills, list) or not isinstance(accounts, list):
        return HttpResponseBadRequest("'bills' and 'accounts' must be lists")
    if len(bills) > 5000 or len(accounts) > 200:
        return HttpResponseBadRequest('Too many records')

    existing = UserData.objects.filter(user=owner).first()
    try:
        if 'paycheckPlans' in payload:
            plans = _validate_paycheck_plans(payload['paycheckPlans'])
        elif 'paycheckPlan' in payload:
            # older single-plan client -> migrate into the list
            single = _validate_plan_item(payload['paycheckPlan']) if payload['paycheckPlan'] is not None else None
            plans = [single] if single else []
        else:
            # Key omitted (e.g. an older tab) -> keep whatever is stored
            plans = (existing.data or {}).get('paycheckPlans') if existing else None
        if 'customCategories' in payload:
            custom_categories = _validate_custom_categories(payload['customCategories'])
        else:
            custom_categories = (existing.data or {}).get('customCategories') if existing else None
        if 'events' in payload:
            events = _validate_events(payload['events'])
        else:
            # Key omitted (e.g. an older tab) -> keep whatever is stored
            events = (existing.data or {}).get('events') if existing else None
        if 'brandIcon' in payload:
            brand_icon = payload.get('brandIcon')
        else:
            brand_icon = (existing.data or {}).get('brandIcon') if existing else ''
        if not isinstance(brand_icon, str):
            brand_icon = ''
        if len(brand_icon) > 400_000:
            raise ValueError('brand icon is too large (max ~400 KB)')
        if 'brandEmoji' in payload:
            brand_emoji = payload.get('brandEmoji')
        else:
            brand_emoji = (existing.data or {}).get('brandEmoji') if existing else ''
        brand_emoji = str(brand_emoji or '')[:8]
        if 'activePaycheckPlanId' in payload:
            active_plan = payload.get('activePaycheckPlanId')
            if active_plan is not None and (isinstance(active_plan, bool) or not isinstance(active_plan, int) or active_plan <= 0 or active_plan >= 9_007_199_254_740_991):
                raise ValueError('activePaycheckPlanId must be a positive id or null')
        else:
            # Key omitted (e.g. an older tab) -> keep whatever is stored
            active_plan = (existing.data or {}).get('activePaycheckPlanId') if existing else None
    except ValueError as exc:
        return HttpResponseBadRequest(str(exc))

    doc = {
        'appName': str(payload.get('appName') or 'BillFlow')[:60],
        'budgets': payload.get('budgets') if isinstance(payload.get('budgets'), dict) else {},
        'bills': bills,
        'accounts': accounts,
        'paycheckPlans': plans,
        'customCategories': custom_categories,
        'events': events,
        'brandIcon': brand_icon,
        'brandEmoji': brand_emoji,
        'activePaycheckPlanId': active_plan,
    }
    obj, _created = UserData.objects.get_or_create(user=owner, defaults={'data': doc})
    if obj.data != doc:
        obj.data = doc
        obj.save(update_fields=['data', 'updated_at'])
    return JsonResponse({'ok': True})


def login_view(request):
    """Styled sign-in page offering Google authentication and a local
    (email + password) sign-in / sign-up for people without a Google
    account. Sign-ups wait for admin approval before they can sign in."""
    if request.user.is_authenticated:
        return redirect('home')
    return render(request, 'account/login.html', {
        'google_ready': _google_ready(),
        'show_signup': request.GET.get('signup') == '1',
    })


def _flash(request, level, text):
    messages.add_message(request, level, text)
    return redirect('login_page')


def local_signup(request):
    """Create a local (email + password) account. It starts INACTIVE and
    waits in the admin's Settings → Local accounts queue until approved."""
    if request.method != 'POST':
        return redirect('login')
    email = (request.POST.get('email') or '').strip().lower()
    password = request.POST.get('password') or ''
    confirm = request.POST.get('confirm') or ''
    name = (request.POST.get('name') or '').strip()[:60]
    if not email or not password:
        return _flash(request, messages.ERROR, 'Enter an email and a password.')
    try:
        validate_email(email)
    except ValidationError:
        return _flash(request, messages.ERROR, 'That does not look like a valid email address.')
    if password != confirm:
        return _flash(request, messages.ERROR, 'The two passwords do not match.')
    User = get_user_model()
    existing = User.objects.filter(email__iexact=email).first()
    if existing is not None:
        if not existing.has_usable_password():
            return _flash(request, messages.ERROR, 'An account with that email already signs in with Google — use the Continue with Google button.')
        return _flash(request, messages.ERROR, 'An account with that email already exists.')
    try:
        validate_password(password)
    except ValidationError as exc:
        return _flash(request, messages.ERROR, ' '.join(exc.messages) or 'That password is not strong enough.')
    # Username: the email itself, de-duplicated if already taken.
    username = email
    suffix = 1
    while User.objects.filter(username__iexact=username).exists():
        suffix += 1
        username = f'{email}.{suffix}'
    user = User.objects.create_user(
        username=username, email=email, password=password,
        first_name=name, is_active=False)  # inactive until an admin approves
    logger.info('[BillFlow] local sign-up %s created — waiting for approval', email)
    return _flash(request, messages.SUCCESS,
                  f'Account created for {email}. It is waiting for an admin to approve it — '
                  'you will be able to sign in once that is done.')


def local_login(request):
    """Email + password sign-in for approved local accounts. The standard
    login signal still runs (share invites activate, admin access ensured)."""
    if request.method != 'POST':
        return redirect('login')
    email = (request.POST.get('email') or '').strip().lower()
    password = request.POST.get('password') or ''
    User = get_user_model()
    user = User.objects.filter(email__iexact=email).first() if email else None
    if user is None or not user.has_usable_password() or not user.check_password(password):
        return _flash(request, messages.ERROR, 'Invalid email or password.')
    if not user.is_active:
        return _flash(request, messages.ERROR, 'This account is waiting for an admin to approve it.')
    # Two auth backends are configured, so login() needs the backend spelled out.
    user.backend = 'django.contrib.auth.backends.ModelBackend'
    auth_login(request, user)
    return redirect('home')


def _is_admin_user(user):
    """Who can approve local sign-ups: the deployment's admin account(s)
    (the same is_staff/is_superuser flag the ensure-admin system grants)."""
    return bool(user.is_authenticated and (user.is_staff or user.is_superuser))


def _pending_account_dict(u):
    return {
        'id': u.pk,
        'email': u.email or '',
        'name': (u.get_full_name() or u.username or '')[:60],
        'joined': u.date_joined.strftime('%b %d, %Y'),
    }


@login_required
@require_http_methods(['GET', 'POST'])
def api_local_accounts(request):
    """Admin queue of local (email + password) sign-ups awaiting approval."""
    if not _is_admin_user(request.user):
        return JsonResponse({'error': 'Admin access required.'}, status=403)
    User = get_user_model()
    if request.method == 'GET':
        pending = User.objects.filter(is_active=False).order_by('pk')
        return JsonResponse({'pending': [_pending_account_dict(u) for u in pending]})
    payload = _json_body(request)
    if payload is None:
        return HttpResponseBadRequest('Invalid JSON')
    user = User.objects.filter(pk=payload.get('id'), is_active=False).first()
    if user is None:
        return HttpResponseNotFound('No pending account with that id')
    action = str(payload.get('action') or '')
    if action == 'approve':
        user.is_active = True
        user.save(update_fields=['is_active'])
        logger.info('[BillFlow] local account %s approved by %s',
                    user.email or user.username, request.user.email)
        return JsonResponse({'ok': True})
    if action == 'reject':
        logger.info('[BillFlow] local sign-up %s rejected by %s',
                    user.email or user.username, request.user.email)
        user.delete()
        return JsonResponse({'ok': True})
    return HttpResponseBadRequest('Unknown action')


def _resolve_active_page(request):
    """Return (page_owner, role) for the page the user is currently viewing.

    role 'owner' means the user's own page; otherwise the role granted by
    the membership (editor/viewer). Falls back to the user's own page when
    the session points at a page they no longer have access to.
    """
    active = request.session.get('bf_active_page')
    if active and active != 'mine':
        try:
            membership = Membership.objects.select_related('owner').get(
                member=request.user, owner__pk=int(active))
            return membership.owner, membership.role
        except (Membership.DoesNotExist, TypeError, ValueError):
            pass
    return request.user, 'owner'


def _json_body(request):
    """Parse a JSON object body; None when missing/malformed."""
    try:
        payload = json.loads(request.body.decode('utf-8'))
    except (ValueError, UnicodeDecodeError):
        return None
    return payload if isinstance(payload, dict) else None


def _validate_plan_item(raw):
    """Validate one paycheck plan; returns a cleaned dict or raises ValueError."""
    if not isinstance(raw, dict):
        raise ValueError('each paycheck plan must be an object')
    amount = raw.get('amount', 0)
    if isinstance(amount, bool) or not isinstance(amount, (int, float)) or amount < 0 or amount > 10_000_000:
        raise ValueError('paycheck amount must be a number between 0 and 10,000,000')
    def _clean_date(value, label):
        if not value:
            return ''
        if not isinstance(value, str):
            raise ValueError(f'{label} must be a string')
        try:
            datetime.date.fromisoformat(value)
        except ValueError:
            raise ValueError(f'{label} must be a YYYY-MM-DD date')
        return value[:10]

    pdate = _clean_date(raw.get('date') or '', 'paycheck date')
    ndate = _clean_date(raw.get('nextDate') or '', 'next paycheck date')
    allocations = raw.get('allocations')
    if allocations is None:
        allocations = {}
    if not isinstance(allocations, dict):
        raise ValueError('allocations must be an object of bill id -> amount')
    if len(allocations) > 5000:
        raise ValueError('Too many allocations')
    clean = {}
    for key, value in allocations.items():
        if isinstance(value, dict):
            # Per-month shape used by the month-by-month planner:
            # { billId: { 'YYYY-MM': amount } } — one entry per occurrence,
            # so the same bill can be planned across several months.
            if len(value) > 60:
                raise ValueError('too many planned months for one bill')
            months = {}
            for ym, amt in value.items():
                ymk = str(ym)[:7]
                if not re.fullmatch(r'\d{4}-(?:0[1-9]|1[0-2])', ymk):
                    raise ValueError('allocation months must look like YYYY-MM')
                if isinstance(amt, bool) or not isinstance(amt, (int, float)) or amt < 0 or amt > 1_000_000:
                    raise ValueError('allocation amounts must be numbers between 0 and 1,000,000')
                months[ymk] = round(float(amt), 2)
            clean[str(key)[:40]] = months
        else:
            # Legacy flat shape ({ billId: amount }); still accepted so older
            # saved documents keep validating until the client migrates them.
            if isinstance(value, bool) or not isinstance(value, (int, float)) or value < 0 or value > 1_000_000:
                raise ValueError('allocation amounts must be numbers between 0 and 1,000,000')
            clean[str(key)[:40]] = round(float(value), 2)
    plan = {'amount': round(float(amount), 2), 'date': pdate, 'nextDate': ndate, 'allocations': clean}
    pid = raw.get('id')
    # Plans created in the app use Date.now() ids (~1.7e12) — the old 2**31 cap
    # silently STRIPPED them on every save, so after a reload paychecks had no
    # id and assigning bills/events to one quietly failed. Accept any JS-safe
    # integer instead.
    if isinstance(pid, int) and 0 < pid < 9_007_199_254_740_991:
        plan['id'] = pid
    return plan


def _validate_paycheck_plans(raw):
    """Validate the paycheck-plans list. Returns a cleaned list or raises."""
    if raw is None:
        return None
    if not isinstance(raw, list):
        raise ValueError('paycheckPlans must be a list')
    if len(raw) > 50:
        raise ValueError('Too many paycheck plans (max 50)')
    return [_validate_plan_item(item) for item in raw]


def _validate_events(raw):
    """Validate the events list (Event Planner: birthdays, holidays, trips).
    Returns a cleaned list or raises ValueError."""
    if raw is None:
        return None
    if not isinstance(raw, list):
        raise ValueError('events must be a list')
    if len(raw) > 500:
        raise ValueError('Too many events (max 500)')
    clean = []
    for raw_event in raw:
        if not isinstance(raw_event, dict):
            raise ValueError('each event must be an object')
        title = str(raw_event.get('title') or '').strip()[:80]
        if not title:
            raise ValueError('event title must not be empty')
        date = str(raw_event.get('date') or '')[:10]
        try:
            datetime.date.fromisoformat(date)
        except ValueError:
            raise ValueError('event date must be a YYYY-MM-DD date')
        etype = str(raw_event.get('type') or 'other')[:20]
        if etype not in ('birthday', 'christmas', 'holiday', 'trip', 'other'):
            etype = 'other'
        budget = raw_event.get('budget', 0)
        if isinstance(budget, bool) or not isinstance(budget, (int, float)) or budget < 0 or budget > 1_000_000:
            raise ValueError('event budget must be a number between 0 and 1,000,000')
        event = {
            'title': title,
            'person': str(raw_event.get('person') or '')[:60],
            'type': etype,
            'date': date,
            'budget': round(float(budget), 2),
            'yearly': bool(raw_event.get('yearly')),
            'notes': str(raw_event.get('notes') or '')[:300],
        }
        eid = raw_event.get('id')
        # Same JS-safe-integer rule as paycheck plans: Date.now() ids must
        # survive the round-trip or edit/delete/funding assignments break.
        if isinstance(eid, int) and 0 < eid < 9_007_199_254_740_991:
            event['id'] = eid
        clean.append(event)
    return clean


def _validate_custom_categories(raw):
    """Validate custom bill categories: {key: {label, icon, color}}."""
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise ValueError('customCategories must be an object')
    if len(raw) > 100:
        raise ValueError('Too many custom categories (max 100)')
    clean = {}
    for key, cfg in raw.items():
        k = str(key).strip()[:40]
        if not k:
            raise ValueError('custom category key must not be empty')
        if not isinstance(cfg, dict):
            raise ValueError('each custom category must be an object')
        label = str(cfg.get('label', '')).strip()[:60]
        if not label:
            raise ValueError('custom category label must not be empty')
        clean[k] = {
            'label': label,
            'icon': str(cfg.get('icon', 'fa-tag'))[:40],
            'color': str(cfg.get('color', 'gray'))[:20],
        }
    return clean


@login_required
@require_http_methods(['GET', 'POST', 'DELETE'])
def api_sharing(request):
    """Manage who has access to the signed-in user's own BillFlow page."""
    if request.method == 'GET':
        members = [
            {
                'email': m.member.email,
                'role': m.role,
                'name': (m.member.get_full_name() or m.member.username or m.member.email),
            }
            for m in Membership.objects.filter(owner=request.user)
                                       .select_related('member').order_by('created_at')
        ]
        pending = [
            {'email': p.email, 'role': p.role}
            for p in PendingInvite.objects.filter(owner=request.user).order_by('created_at')
        ]
        return JsonResponse({'members': members, 'pending': pending})

    payload = _json_body(request)
    if payload is None:
        return HttpResponseBadRequest('Invalid JSON')
    email = str(payload.get('email', '')).strip().lower()
    role = str(payload.get('role', 'editor'))
    if role not in (Membership.ROLE_EDITOR, Membership.ROLE_VIEWER):
        return HttpResponseBadRequest('Role must be editor or viewer')

    if request.method == 'POST':
        try:
            validate_email(email)
        except Exception:
            return HttpResponseBadRequest('Enter a valid email address')
        if email == (request.user.email or '').strip().lower():
            return HttpResponseBadRequest("That's your own account")
        existing_user = get_user_model().objects.filter(email__iexact=email).first()
        if existing_user is not None:
            _, created = Membership.objects.update_or_create(
                owner=request.user, member=existing_user, defaults={'role': role})
            PendingInvite.objects.filter(owner=request.user, email__iexact=email).delete()
            return JsonResponse({'ok': True, 'status': 'added' if created else 'updated'})
        PendingInvite.objects.update_or_create(
            owner=request.user, email=email, defaults={'role': role})
        return JsonResponse({'ok': True, 'status': 'invited'})

    # DELETE - remove a member and/or a pending invite by email
    removed = 0
    member_user = get_user_model().objects.filter(email__iexact=email).first()
    if member_user is not None:
        removed += Membership.objects.filter(owner=request.user, member=member_user).delete()[0]
    removed += PendingInvite.objects.filter(owner=request.user, email__iexact=email).delete()[0]
    return JsonResponse({'ok': True, 'removed': removed > 0})


@login_required
@require_http_methods(['POST'])
def api_sharing_select(request):
    """Switch which page the signed-in user is viewing (form or JSON post)."""
    page = request.POST.get('page')
    if page is None:
        payload = _json_body(request)
        if payload is None:
            return HttpResponseBadRequest('Invalid JSON')
        page = str(payload.get('page', 'mine'))
    page = str(page)
    if page != 'mine':
        try:
            Membership.objects.get(member=request.user, owner__pk=int(page))
        except (Membership.DoesNotExist, TypeError, ValueError):
            return JsonResponse({'error': 'No access to that page'}, status=403)
        request.session['bf_active_page'] = str(int(page))
    else:
        request.session['bf_active_page'] = 'mine'
    return redirect('home')


MAX_CHAT_BODY = 2000
CHAT_PAGE_LIMIT = 200  # newest messages returned on a full load


def _display_name(user):
    """Best-effort display name, same rule the sidebar/sharing views use."""
    return (user.get_full_name() or '').strip() or user.email or user.username


def _chat_message_dict(m):
    return {
        'id': m.id,
        'conversation': m.conversation_id,
        'sender': _display_name(m.sender),
        'email': m.sender.email,
        'body': m.body,
        'created_at': m.created_at,
    }


def _ensure_team_conversation(owner):
    conv, _created = ChatConversation.objects.get_or_create(
        page_owner=owner, kind=ChatConversation.KIND_PAGE)
    return conv


def _unread_count(conv, user):
    read = ChatRead.objects.filter(conversation=conv, user=user).first()
    last_read = read.last_read_id if read else 0
    return conv.messages.filter(id__gt=last_read).count()


def _mark_read(conv, user, up_to=None):
    """Advance the user's read marker (never backwards)."""
    if up_to is None:
        up_to = conv.messages.order_by('-id').values_list('id', flat=True).first() or 0
    read = ChatRead.objects.filter(conversation=conv, user=user).first()
    if read and read.last_read_id >= up_to:
        return
    ChatRead.objects.update_or_create(
        conversation=conv, user=user, defaults={'last_read_id': up_to})


def _conversation_dict(conv, user):
    last = conv.messages.select_related('sender').order_by('-id').first()
    other = conv.participants_for(user)
    return {
        'id': conv.id,
        'kind': conv.kind,
        'name': _display_name(other) if other else 'Team chat',
        'peer_email': other.email if other else '',
        'unread': _unread_count(conv, user),
        'last_id': last.id if last else 0,
        'last_body': last.body[:120] if last else '',
        'last_sender': _display_name(last.sender) if last else '',
        'last_at': last.created_at if last else None,
    }


def _visible_conversations(owner, user):
    """The team chat plus the user's own direct chats on this page."""
    team = _ensure_team_conversation(owner)
    direct_ids = list(ChatParticipant.objects.filter(
        conversation__page_owner=owner,
        conversation__kind=ChatConversation.KIND_DIRECT,
        user=user,
    ).values_list('conversation_id', flat=True))
    direct = []
    for conv in ChatConversation.objects.filter(id__in=direct_ids).prefetch_related('participants__user'):
        other = conv.participants_for(user)
        # Hide a direct chat when the other person no longer has page access.
        if other is None or (other != owner and not Membership.objects.filter(owner=owner, member=other).exists()):
            continue
        direct.append(conv)
    return [team] + direct


def _get_visible_conversation(conv_id, owner, user):
    """Fetch a conversation of this page the user may open, or None."""
    try:
        conv = ChatConversation.objects.get(pk=int(conv_id), page_owner=owner)
    except (ChatConversation.DoesNotExist, TypeError, ValueError):
        return None
    if conv.kind == ChatConversation.KIND_DIRECT and not conv.participants.filter(user=user).exists():
        return None
    return conv


@login_required
@require_http_methods(['GET', 'POST', 'DELETE'])
def api_chat(request):
    """Chat for the page currently being viewed.

    Every page has a team conversation shared with everyone who has
    access, plus 1-on-1 direct chats between any two of those people.

    GET                          -> conversation list (unread counts) + members
    GET ?conversation=<id> [&after=<id>]
                                 -> messages of one conversation; marks it read
    POST {conversation, body}    -> send to a conversation
    POST {direct: <email>, [body]}
                                 -> start (or reuse) a 1-on-1 chat, optionally
                                    with a first message
    DELETE {id}                  -> remove a message (its sender, or the page
                                    owner for team-chat moderation)
    """
    owner, role = _resolve_active_page(request)

    if request.method == 'GET':
        conv_id = (request.GET.get('conversation') or '').strip()
        if not conv_id:
            members = [
                {'name': _display_name(owner), 'email': owner.email, 'role': 'owner'}
            ] + [
                {'name': _display_name(m.member), 'email': m.member.email, 'role': m.role}
                for m in Membership.objects.filter(owner=owner)
                                           .select_related('member').order_by('created_at')
            ]
            convs = [_conversation_dict(c, request.user)
                     for c in _visible_conversations(owner, request.user)]
            return JsonResponse({
                'page_owner': owner.id,
                'can_post': role != 'viewer',
                'members': members,
                'conversations': convs,
            })

        conv = _get_visible_conversation(conv_id, owner, request.user)
        if conv is None:
            return HttpResponseNotFound('No such conversation')
        qs = conv.messages.select_related('sender')
        after_raw = (request.GET.get('after') or '').strip()
        try:
            if after_raw:
                after = int(after_raw)
                messages = list(qs.filter(id__gt=after).order_by('id')[:CHAT_PAGE_LIMIT])
            else:
                messages = list(qs.order_by('-id')[:CHAT_PAGE_LIMIT])[::-1]
        except ValueError:
            return HttpResponseBadRequest('Invalid after value')
        _mark_read(conv, request.user)
        return JsonResponse({
            'page_owner': owner.id,
            'can_post': role != 'viewer',
            'conversation': _conversation_dict(conv, request.user),
            'messages': [_chat_message_dict(m) for m in messages],
        })

    if role == 'viewer':
        return JsonResponse({'error': 'This page is shared with you as view-only.'}, status=403)

    payload = _json_body(request)
    if payload is None:
        return HttpResponseBadRequest('Invalid JSON')
    body = str(payload.get('body', '')).strip()

    if request.method == 'POST':
        direct = str(payload.get('direct') or '').strip()
        if direct:
            # Start (or reuse) a 1-on-1 chat with another person on this page.
            target = get_user_model().objects.filter(email__iexact=direct).first()
            if target is None and direct.isdigit():
                target = get_user_model().objects.filter(pk=int(direct)).first()
            if target is None:
                return HttpResponseBadRequest('No such person')
            if target == request.user:
                return HttpResponseBadRequest("That's you")
            if target != owner and not Membership.objects.filter(owner=owner, member=target).exists():
                return HttpResponseBadRequest('That person does not have access to this page')
            conv = ChatConversation.objects.filter(
                page_owner=owner, kind=ChatConversation.KIND_DIRECT,
                participants__user=request.user,
            ).filter(participants__user=target).first()
            if conv is None:
                conv = ChatConversation.objects.create(page_owner=owner, kind=ChatConversation.KIND_DIRECT)
                ChatParticipant.objects.create(conversation=conv, user=request.user)
                ChatParticipant.objects.create(conversation=conv, user=target)
            if not body:
                return JsonResponse({'ok': True, 'conversation': _conversation_dict(conv, request.user)})
        else:
            conv = _get_visible_conversation(payload.get('conversation'), owner, request.user)
            if conv is None:
                return HttpResponseBadRequest('Pick a valid conversation')

        if not body:
            return HttpResponseBadRequest('Message cannot be empty')
        msg = ChatMessage.objects.create(
            conversation=conv, page_owner=owner, sender=request.user, body=body[:MAX_CHAT_BODY])
        _mark_read(conv, request.user, msg.id)
        return JsonResponse({'ok': True, 'message': _chat_message_dict(msg)})

    # DELETE - a message's sender can always remove it; the page owner can
    # also moderate anything in the team chat.
    try:
        msg = ChatMessage.objects.select_related('conversation').get(
            pk=int(payload.get('id')), page_owner=owner)
    except (ChatMessage.DoesNotExist, TypeError, ValueError):
        return HttpResponseNotFound('No such message')
    conv = msg.conversation
    if conv.kind == ChatConversation.KIND_DIRECT and not conv.participants.filter(user=request.user).exists():
        return HttpResponseNotFound('No such message')
    can_delete = msg.sender == request.user or (
        conv.kind == ChatConversation.KIND_PAGE and owner == request.user)
    if not can_delete:
        return JsonResponse({'error': 'You can only delete your own messages.'}, status=403)
    msg.delete()
    return JsonResponse({'ok': True})
