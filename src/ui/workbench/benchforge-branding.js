import logo from './benchforge-logo.png';
import './benchforge-branding.css';

// Both parts are windows into the original transparent 680 × 176 wordmark.
const mark = {left: 0, top: 2, width: 140, height: 140};
const name = {left: 157, top: 37, width: 523, height: 105};

export function registerBenchForgeBranding(ctx, React, t) {
  function artwork(region, width) {
    const scale = width / region.width;
    return React.createElement('span', {
      className: 'bfw-brand-artwork',
      'aria-hidden': true,
      style: {
        width,
        height: region.height * scale,
        maskImage: `url("${logo}")`,
        maskSize: `${680 * scale}px ${176 * scale}px`,
        maskPosition: `-${region.left * scale}px -${region.top * scale}px`,
      },
    });
  }

  const slots = {
    'sidebar.brand.mark': ({size = 24}) => artwork(mark, size),
    'sidebar.brand.name': () => artwork(name, 116),
    'conversation.hero.brand.mark': ({size = 34}) =>
      React.createElement('span', {className: 'bfw-brand-home'},
        artwork(mark, size), React.createElement('span', null, t('homeHeadline'))),
  };
  for (const [slot, render] of Object.entries(slots)) {
    ctx.slots.inject(slot, () => ctx.slots.register({name: slot, id: 'benchforge-brand'}, render));
  }
}
