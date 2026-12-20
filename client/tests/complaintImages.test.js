import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { test } from 'node:test';
import { normalizeCitizenComplaint } from '../src/services/normalizeCitizenComplaint.js';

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


test('normalizer preserves explicit has_image true', () => {
  const result = normalizeCitizenComplaint({
    id: '1',
    has_image: true,
  });
  assert.equal(result.has_image, true);
});

test('normalizer preserves explicit has_image false even if image_url present', () => {
  const result = normalizeCitizenComplaint({
    id: '2',
    has_image: false,
    image_url: '/api/complaints/2/image',
  });
  assert.equal(result.has_image, false);
});

test('normalizer derives has_image from production image_url-only payload', () => {
  const result = normalizeCitizenComplaint({
    id: '3',
    image_url: '/api/complaints/3/image',
  });
  assert.equal(result.has_image, true);
});

test('normalizer marks complaint without image as has_image false', () => {
  const result = normalizeCitizenComplaint({ id: '4' });
  assert.equal(result.has_image, false);
});

test('normalizer treats blank image_url as no image', () => {
  const result = normalizeCitizenComplaint({
    id: '5',
    image_url: '   ',
  });
  assert.equal(result.has_image, false);
});

test('citizen flow never uses list image_url as img src; always resolves via image-url', () => {
  assert.match(
    complaintServiceSource,
    /rows\.map\(normalizeCitizenComplaint\)/
  );
  assert.match(
    complaintServiceSource,
    /\/image-url/
  );
  assert.doesNotMatch(
    citizenDashboardSource,
    /src=\{[^}]*image_url/
  );
});
