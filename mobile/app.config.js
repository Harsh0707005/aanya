// app.json holds the settings. This only adds the Firebase file when it is
// present: the release build writes it from a secret, and a plain checkout
// (or Expo Go) builds without it and simply has no notifications.
const fs = require('fs');
const path = require('path');

module.exports = ({ config }) => {
  const file = path.join(__dirname, 'google-services.json');
  if (fs.existsSync(file)) config.android = { ...(config.android || {}), googleServicesFile: './google-services.json' };
  return config;
};
