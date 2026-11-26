"use client";

import { useRef, useState } from "react";

/** The launch film under the hero: a poster with a play button, then the
 * native player with sound once someone asks for it. Nothing autoplays. */
export default function Film() {
  const video = useRef<HTMLVideoElement | null>(null);
  const [started, setStarted] = useState(false);

  const play = () => {
    setStarted(true);
    const v = video.current;
    if (!v) return;
    v.controls = true;
    void v.play().catch(() => {});
  };

  return (
    <section className="film" aria-labelledby="film-title">
      <div className="wrap">
        <div className="film-head">
          <p className="eyebrow" id="film-title">See her work</p>
          <p className="film-sub">Two minutes, one ordinary day.</p>
        </div>
        <div className={`film-frame${started ? " is-playing" : ""}`}>
          <video
            ref={video}
            className="film-video"
            src="/film/aanya-film.mp4"
            poster="/film/poster.jpg"
            preload="metadata"
            playsInline
            onEnded={() => setStarted(false)}
          />
          {started ? null : (
            <button type="button" className="film-play" onClick={play} aria-label="Play the film, 2 minutes 10 seconds">
              <span className="film-play-disc" aria-hidden="true">
                <svg viewBox="0 0 24 24"><path d="M8.3 5.5v13l11-6.5Z" /></svg>
              </span>
              <span className="film-play-text">
                Watch the film <span>2:10</span>
              </span>
            </button>
          )}
        </div>
      </div>
    </section>
  );
}
