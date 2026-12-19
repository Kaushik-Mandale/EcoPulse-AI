import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { test } from 'node:test';

const complaintImageSource = readFileSync(
  new URL('../src/components/ComplaintImage.jsx', import.meta.url),
  'utf8',
);
const complaintServiceSource = readFileSync(
  new URL('../src/services/complaintService.js', import.meta.url),
  'utf8',
);
const citizenDashboardSource = readFileSync(
  new URL('../src/pages/DashboardPage.jsx', import.meta.url),
  'utf8',
);
const adminDashboardSource = readFileSync(
  new URL('../src/pages/AdminDashboardPage.jsx', import.meta.url),
  'utf8',
);

test('complaint images render resolver URLs and give an unavailable placeholder', () => {
  assert.match(complaintServiceSource, /\/image-url/);
  assert.match(complaintImageSource, /src=\{src\}/);
  assert.match(complaintImageSource, /if \(!hasImage\) message = noImageMessage/);
  assert.match(complaintImageSource, /else if \(!src \|\| failedSrc === src\) message = errorMessage/);
  assert.match(complaintImageSource, /Complaint photo unavailable\./);
  assert.match(complaintImageSource, /Retry photo/);
  assert.match(complaintImageSource, /onClick=\{onRetry\}/);
  assert.match(citizenDashboardSource, /<ComplaintImage/);
  assert.match(adminDashboardSource, /<ComplaintImage/);
  assert.match(citizenDashboardSource, /resolveComplaintImage\(complaint\.id\)/);
  assert.match(adminDashboardSource, /resolveComplaintImage\(selectedComplaint\.id\)/);
  assert.match(citizenDashboardSource, /Complaint Photograph/);
  assert.match(citizenDashboardSource, /noImageMessage="No photograph attached"/);
  assert.match(citizenDashboardSource, /errorMessage="Unable to load photograph"/);
  assert.match(citizenDashboardSource, /retryComplaintImage\(selectedComplaint\.id\)/);
  assert.match(citizenDashboardSource, /const retryComplaintImage = async \(complaintId\) => \{[\s\S]*?await resolveComplaintImage\(complaintId\)/);
});
