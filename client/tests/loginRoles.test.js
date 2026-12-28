import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { test } from 'node:test';

const threePortalsSource = readFileSync(new URL('../src/components/auth/ThreePortalLogins.jsx', import.meta.url), 'utf8');
const collectorLoginSource = readFileSync(new URL('../src/components/auth/CollectorPortalLogin.jsx', import.meta.url), 'utf8');
const driverLoginSource = readFileSync(new URL('../src/components/auth/DriverPortalLogin.jsx', import.meta.url), 'utf8');
const citizenLoginSource = readFileSync(new URL('../src/components/auth/CitizenPortalLogin.jsx', import.meta.url), 'utf8');
const otpVerifySource = readFileSync(new URL('../src/pages/OtpVerifyPage.jsx', import.meta.url), 'utf8');

test('Admin tab mounts CollectorPortalLogin locked to role admin', () => {
  assert.match(
    threePortalsSource,
    /activePortal === 'admin' && <CollectorPortalLogin defaultRole="admin" restrictRole/,
  );
  assert.doesNotMatch(
    threePortalsSource,
    /activePortal === 'admin' && <CollectorPortalLogin[^>]*defaultRole="collector"/,
  );
});

test('Collector tab mounts CollectorPortalLogin locked to role collector', () => {
  assert.match(
    threePortalsSource,
    /activePortal === 'field' && fieldRole === 'collector' && <CollectorPortalLogin defaultRole="collector" restrictRole/,
  );
});

test('CollectorPortalLogin enforces effectiveRole from defaultRole when restrictRole is true', () => {
  assert.match(collectorLoginSource, /const effectiveRole = restrictRole \? defaultRole : requestedRole;/);
  assert.match(collectorLoginSource, /loginUser\(\{[^}]*role:\s*effectiveRole/);
  assert.doesNotMatch(collectorLoginSource, /role:\s*'collector'/);
});

test('Driver portal login submits role driver', () => {
  assert.match(driverLoginSource, /loginUser\(\{[^}]*role:\s*'driver'/);
});

test('Citizen OTP login submits role citizen', () => {
  assert.match(citizenLoginSource, /loginWithOtp\(\{[^}]*role:\s*'citizen'/);
  assert.match(otpVerifySource, /role:\s*location\.state\?\.role \|\| 'citizen'/);
});

test('Municipal password login does not require MFA code or enrollment UI', () => {
  assert.doesNotMatch(collectorLoginSource, /mfa_code/);
  assert.doesNotMatch(collectorLoginSource, /Authenticator code/i);
  assert.doesNotMatch(collectorLoginSource, /Set up authenticator/i);
  assert.doesNotMatch(collectorLoginSource, /\/auth\/mfa\/enrollment\//);
  assert.doesNotMatch(collectorLoginSource, /createMfaQrDataUrl/);
  assert.doesNotMatch(threePortalsSource, /require MFA/i);
});
