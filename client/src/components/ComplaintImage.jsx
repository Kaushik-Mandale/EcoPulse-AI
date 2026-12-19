import React, { useEffect, useState } from 'react';

const ComplaintImage = ({
  src,
  hasImage,
  loading = false,
  alt = 'Complaint evidence',
  containerClassName = '',
  onRetry,
  noImageMessage = 'No photo attached.',
  errorMessage = 'Complaint photo unavailable.',
}) => {
  const [failedSrc, setFailedSrc] = useState('');

  useEffect(() => {
    setFailedSrc('');
  }, [src]);

  let message = '';
  if (!hasImage) message = noImageMessage;
  else if (loading) message = 'Loading complaint photo…';
  else if (!src || failedSrc === src) message = errorMessage;

  return (
    <div
      className={`flex items-center justify-center overflow-hidden rounded-lg bg-slate-50 ${containerClassName}`}
      role={message ? (loading ? 'status' : 'group') : undefined}
      aria-label={message && !loading ? message : undefined}
    >
      {message ? (
        <div className="flex flex-col items-center gap-2 px-3 text-center text-xs font-semibold text-slate-500">
          <span>{message}</span>
          {hasImage && !loading && onRetry && (
            <button
              type="button"
              onClick={onRetry}
              className="rounded-md px-2 py-1 font-bold text-emerald-700 hover:bg-emerald-50 focus-visible:outline focus-visible:outline-2 focus-visible:outline-emerald-600"
            >
              Retry photo
            </button>
          )}
        </div>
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
