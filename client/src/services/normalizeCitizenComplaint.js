export const normalizeCitizenComplaint = (complaint) => {
  if (!complaint || typeof complaint !== 'object') {
    return complaint;
  }

  const hasExplicitFlag = typeof complaint.has_image === 'boolean';
  const hasMediatedImageUrl =
    typeof complaint.image_url === 'string' &&
    complaint.image_url.trim().length > 0;

  return {
    ...complaint,
    has_image: hasExplicitFlag ? complaint.has_image : hasMediatedImageUrl,
  };
};
