import React, { memo, useId } from 'react';

/** One small local illustration for the open workspace and sign-in page.
 * IDs are per instance because several panes may share the same document. */
export const WorkspaceLandscape = memo(function WorkspaceLandscape({ className }: { className?: string }) {
  const key = useId().replace(/:/g, '');
  const id = (part: string) => `${key}-${part}`;
  const url = (part: string) => `url(#${id(part)})`;
  return (
    <svg className={className} aria-hidden="true" focusable="false" viewBox="0 0 720 240" fill="none">
      <defs>
        <linearGradient id={id('mist')} x1="0" y1="0" x2="0" y2="1">
          <stop stopColor="currentColor" stopOpacity=".25" />
          <stop offset="1" stopColor="currentColor" stopOpacity=".025" />
        </linearGradient>
        <linearGradient id={id('lake')} x1="0" y1="0" x2="0" y2="1">
          <stop stopColor="currentColor" stopOpacity=".12" />
          <stop offset="1" stopColor="currentColor" stopOpacity="0" />
        </linearGradient>
        <g id={id('pine')} fill="currentColor">
          <path d="m0 0 3 12-1.5-1.5 4 9-2.5-1 5 8-4-1.6 6 9-9-2L1 37h-2v-5l-8 1.5 6-8-4 1.2 5-8-3 1 4-9-2 1.5Z" />
        </g>
        <g id={id('grove')}>
          {[[0,18,.55],[6,8,.86],[15,22,.4],[19,14,.64],[27,4,.92],[34,19,.5],[39,0,1.08],
            [48,9,.84],[54,17,.62],[61,12,.74],[68,22,.42],[74,17,.54],[80,23,.39]].map(([x,y,s]) => (
            <use key={x} href={`#${id('pine')}`} transform={`translate(${x} ${y}) scale(${s})`} />
          ))}
        </g>
        <path id={id('shore')} d="M0 133q18-5 33 4l17-1 20 6 20-2 18 4 8-1 21 7 30 1 14 6 53 4 14 3 20 2 6 3H0Z"/>
      </defs>
      <circle cx="435" cy="76" r="30" fill="#E2A453" opacity=".86"/>
      <path d="M0 117 64 99l31-6 32-16 11 1 31-13 29 8 14-2 41 16 37-9 28-14 10-2 30-17 8 2 15-6 31 21 23 10 34 20 33-12 21 2 32-9 55 24 110 8v54H0Z" fill={url('mist')}/>
      <path d="m378 46-13 18-10-1-21 19 7-14-13 1-28 16M184 72l-31 21 7-15-18 4m236-36 24 23-10-4 11 13-22-12" stroke="currentColor" opacity=".09" strokeWidth="2"/>
      <path d="M0 92 41 77l10 2 37-9 27 9 40 6 12 7 18-2 23 12 44 3 40 12 28-4 39 10 67-19 13 3 42-10 23-11 25 2 59-23 28 3 26-12 21 4 25-11 41 13v100H0Z" fill={url('mist')}/>
      <path d="M0 101q52-11 98 8l15-2 55 7 52 15 27 1 66 13 47-1 60-13 18 1 33-7 20 4 66-15 34-1 64-23 70-3v76H0Z" fill={url('mist')}/>
      <path d="M0 156H720V235H0Z" fill={url('lake')}/>
      <g fill="currentColor" opacity=".28">
        <path d="M0 108 44 112 74 120 109 121 136 128 150 127 180 133 232 138 245 142 318 152 326 155H0Z"/>
        <path d="M720 90 691 91 651 107 612 111 587 122 572 122 552 133 516 135 474 149 437 154 422 156H720Z"/>
        <use href={`#${id('grove')}`} transform="translate(554 115) scale(.35)" />
        <use href={`#${id('grove')}`} transform="translate(582 101) scale(.49)" />
        <use href={`#${id('grove')}`} transform="translate(152 122) scale(.36)" />
      </g>
      <g opacity=".88" fill="currentColor">
        <use href={`#${id('shore')}`} />
        <use href={`#${id('grove')}`} transform="translate(2 84) scale(1.55)"/>
        <use href={`#${id('grove')}`} transform="translate(91 126) scale(.72)"/>
        <use href={`#${id('grove')}`} transform="translate(133 137) scale(.56)"/>
        <use href={`#${id('grove')}`} transform="translate(169 147) scale(.32)"/>
        <use href={`#${id('shore')}`} transform="translate(720 -2) scale(-.87 1)"/>
        <use href={`#${id('grove')}`} transform="translate(725 54) scale(-1.42 2.34)"/>
        <use href={`#${id('grove')}`} transform="translate(654 91) scale(-.94 1.45)"/>
        <use href={`#${id('grove')}`} transform="translate(596 116) scale(-.88 1.04)"/>
        <use href={`#${id('grove')}`} transform="translate(554 138) scale(-.56 .57)"/>
      </g>
      <g stroke="currentColor" strokeLinecap="round">
        <path opacity=".35" d="M0 172h153m-99 5h135m-87 5h27m60-9h54m-88 13h64m54-22h55m62-4h47m-146 28h51m42-18h49m78 5h42m-36 7h97m-28-11h154m-101 9h48m-170 17h44m17-4h73m-331 12h102" />
        <path opacity=".23" strokeWidth="2.5" d="M4 176h40m27 8h23m-70 6h32m531-15h51m42-3h38m-50 12h22m-554 17h36" />
        <path opacity=".87" strokeWidth="2.4" d="M228 53q11 0 16 8 3-8 15-11m-1 20q7 0 11 5 1-5 10-7m-9-26q6-1 10 4 2-4 8-5"/>
      </g>
      <path d="m345 183 38-1-7 6h-25Zm18-33v30h-17Zm3 6 12 23h-12Z" fill="currentColor" opacity=".87" />
      <path d="M349 191h28m-17 4h11m-22 4h15" stroke="currentColor" strokeWidth="1.5" strokeLinecap="round" opacity=".35" />
      <path d="M423 163h26m-35 4h24m-6 4h21m-32 7h21m-9 5h13m-20 8h10" stroke="#E2A453" strokeWidth="1.6" strokeLinecap="round" opacity=".64"/>
    </svg>
  );
});
