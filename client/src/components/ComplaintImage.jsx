import React, { useEffect, useState } from 'react';

const ComplaintImage = ({
  src,
  hasImage,
  loading = false,
  alt = 'Complaint evidence',
  containerClassName = '',
}) => {
  const [failedSrc, setFailedSrc] = useState('');

  useEffect(() => {
    setFailedSrc('');
  }, [src]);

  let message = '';
  if (!hasImage) message = 'No photo attached.';
  else if (loading) message = 'Loading complaint photo…';
  else if (!src || failedSrc === src) message = 'Complaint photo unavailable.';

  return (
    <div
      className={`flex items-center justify-center overflow-hidden rounded-lg bg-slate-50 ${containerClassName}`}
      role={message ? (loading ? 'status' : 'img') : undefined}
      aria-label={message && !loading ? message : undefined}
    >
      {message ? (
        <span className="px-3 text-center text-xs font-semibold text-slate-500">{message}</span>
      ) : (
        <img
          src={src}
          alt={alt}
          loading="lazy"
          onError={() => setFailedSrc(src)}
          className="max-h-full max-w-full object-contain"
        />
      )}
    </div>
  );
};

export default ComplaintImage;
