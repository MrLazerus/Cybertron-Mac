// Login and first-run setup (SPEC §4.1), for grids that run with CYBERTRON_AUTH=password. Served
// for "/" while unauthenticated. A grid without a login (the default) never serves this page
// for "/"; opened by hand it goes straight to the app.

import { api, errorText, fetchAuth, setSessionKey, clearSessionKey } from './api.js';
import { $ } from './dom.js';

const MIN_PASSWORD = 8;
const quiet = { quiet401: true };

const panel = $('#login-panel');
const loading = $('#login-loading');
const loginForm = $('#login-form');
const setupForm = $('#setup-form');
const loginError = $('#login-error');
const setupError = $('#setup-error');
const retryBtn = $('#login-retry');

const NO_STORAGE = 'This browser blocks site storage for this page, which Cybertron needs to keep you signed in. '
  + 'Allow storage (leave private mode or relax the tracking protection for this address) and sign in again.';

/** Keep the session key from a login/setup reply. Throws if it cannot survive the page change. */
function keep(reply) {
  if (!setSessionKey(reply && reply.session_key)) {
    clearSessionKey();
    throw new Error(NO_STORAGE);
  }
}

function enter() {
  // Keep a deep link (#/program/3/chat) across the login.
  if (window.location.pathname === '/') {
    // The server served this page for "/" itself. Going to "/#/..." from here would only be a
    // fragment change inside this document (no request, the form would stay); load "/" again.
    window.location.reload();
    return;
  }
  window.location.replace(`/${window.location.hash || ''}`);
}

function show(which) {
  loading.hidden = which !== 'loading';
  loginForm.hidden = which !== 'login';
  setupForm.hidden = which !== 'setup';
  if (which === 'login') $('#login-password').focus();
  if (which === 'setup') $('#setup-token').focus();
}

function fail(node, message) {
  node.textContent = message;
  document.body.classList.remove('error');
  // Restart the red pulse animation.
  void panel.offsetWidth;
  document.body.classList.add('error');
}

function setBusy(form, busy) {
  for (const el of form.querySelectorAll('button, input')) el.disabled = busy;
  form.classList.toggle('is-busy', busy);
}

async function check() {
  show('loading');
  $('#loading-text').textContent = 'Contacting the grid…';
  retryBtn.hidden = true;
  try {
    const auth = await fetchAuth(quiet);
    if (auth.auth === 'none') enter();
    else if (auth.setup_required) show('setup');
    else if (auth.authenticated) enter();
    else show('login');
  } catch (err) {
    $('#loading-text').textContent = errorText(err);
    retryBtn.hidden = false;
  }
}

loginForm.addEventListener('submit', async (e) => {
  e.preventDefault();
  const password = $('#login-password').value;
  if (!password) {
    fail(loginError, 'Enter the password.');
    return;
  }
  loginError.textContent = '';
  setBusy(loginForm, true);
  try {
    keep(await api.post('/api/login', { password, session_key: true }, quiet));
    enter();
  } catch (err) {
    setBusy(loginForm, false);
    if (err.status === 401 || err.status === 403) fail(loginError, 'Access denied. Wrong password.');
    else if (err.status === 429) fail(loginError, 'Too many attempts. Wait a minute, then try again.');
    else if (err.status === 409) check();
    else fail(loginError, errorText(err));
    $('#login-password').select();
  }
});

setupForm.addEventListener('submit', async (e) => {
  e.preventDefault();
  const token = $('#setup-token').value.trim();
  const password = $('#setup-password').value;
  const again = $('#setup-password2').value;
  if (!token) {
    fail(setupError, 'Paste the setup token.');
    return;
  }
  if (password.length < MIN_PASSWORD) {
    fail(setupError, `Choose a password of at least ${MIN_PASSWORD} characters.`);
    return;
  }
  if (password !== again) {
    fail(setupError, 'The passwords do not match.');
    return;
  }
  setupError.textContent = '';
  setBusy(setupForm, true);
  try {
    keep(await api.post('/api/setup', { token, password, session_key: true }, quiet));
  } catch (err) {
    setBusy(setupForm, false);
    if (err.status === 409) {
      // Someone already completed setup: fall through to the normal login.
      show('login');
      fail(loginError, 'Setup was already completed. Sign in with the admin password.');
    } else if (err.status === 401 || err.status === 403) {
      fail(setupError, 'That setup token is not valid.');
    } else if (err.status === 429) {
      fail(setupError, 'Too many attempts. Wait a minute, then try again.');
    } else {
      fail(setupError, errorText(err));
    }
    return;
  }
  // Setup may or may not sign us in; make sure we hold a session before entering.
  try {
    const auth = await api.get('/api/auth', quiet);
    if (!auth.authenticated) keep(await api.post('/api/login', { password, session_key: true }, quiet));
    enter();
  } catch (err) {
    setBusy(setupForm, false);
    show('login');
    fail(loginError, `Password set. Sign in to continue. (${errorText(err)})`);
  }
});

retryBtn.addEventListener('click', check);
check();
