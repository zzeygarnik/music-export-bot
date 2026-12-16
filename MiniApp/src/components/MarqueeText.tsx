import { useEffect, useRef, useState, type CSSProperties } from 'react';

interface MarqueeTextProps {
  text: string;
  isPlaying: boolean;
  className?: string;
}

export function MarqueeText({ text, isPlaying, className = '' }: MarqueeTextProps) {
  const containerRef = useRef<HTMLDivElement>(null);
  const textRef = useRef<HTMLSpanElement>(null);
  const [overflow, setOverflow] = useState(0);

  useEffect(() => {
    const measure = () => {
      const container = containerRef.current;
      const span = textRef.current;
      if (!container || !span) return;
      const diff = span.scrollWidth - container.clientWidth;
      setOverflow(diff > 4 ? diff : 0);
    };
    measure();
    window.addEventListener('resize', measure);
    return () => window.removeEventListener('resize', measure);
  }, [text]);

  const shouldScroll = isPlaying && overflow > 0;
  const duration = `${(overflow / 40 + 3).toFixed(1)}s`;

  const containerStyle: CSSProperties | undefined = shouldScroll
    ? {
        WebkitMaskImage:
          'linear-gradient(to right, transparent 0%, black 5%, black 88%, transparent 100%)',
      }
    : undefined;

  const spanStyle: CSSProperties | undefined = shouldScroll
    ? ({
        animation: `marquee-scroll ${duration} linear infinite`,
        '--marquee-offset': `-${overflow + 24}px`,
      } as CSSProperties)
    : undefined;

  return (
    <div ref={containerRef} className={`overflow-hidden ${className}`} style={containerStyle}>
      <span ref={textRef} className="inline-block whitespace-nowrap" style={spanStyle}>
        {text}
      </span>
    </div>
  );
}
