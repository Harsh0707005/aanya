// Drop-in shape for existing Node test suites that used to
// `require('client/app.js')` and get back `AanyaMarkdown` (as the module's
// default export) with `.AanyaPwaUI` attached. This re-assembles the exact
// same shape from the split lib-cjs/*.js modules.

'use strict';

const markdown = require('./markdown');
const upload = require('./upload');
const convo = require('./convo');
const scroll = require('./scroll');
const files = require('./files');

module.exports = require('./markdown');

module.exports.AanyaPwaUI = {
  relTime: convo.relTime,
  convoItemHTML: convo.convoItemHTML,
  looksLikeImage: upload.looksLikeImage,
  buildUploadFormData: upload.buildUploadFormData,
  pinDroppedFile: upload.pinDroppedFile,
  humanizeUploadError: upload.humanizeUploadError,
  filesFromDataTransfer: upload.filesFromDataTransfer,
  isFileDrag: upload.isFileDrag,
  shouldLoadMore: convo.shouldLoadMore,
  mergeConvoPage: convo.mergeConvoPage,
  CONVO_PAGE_SIZE: convo.CONVO_PAGE_SIZE,
  isNearBottom: scroll.isNearBottom,
  fileUrlWithToken: files.fileUrlWithToken,
  distanceFromBottom: scroll.distanceFromBottom,
  SCROLL_NEAR_BOTTOM_PX: scroll.SCROLL_NEAR_BOTTOM_PX,
};

module.exports.stripAttachedFileBlocks = markdown.stripAttachedFileBlocks;

const chat = require('./chat');
module.exports.chatReducer = chat.chatReducer;
module.exports.stripDispatchAck = chat.stripDispatchAck;
module.exports.hydrateExchangeToMessages = chat.hydrateExchangeToMessages;
module.exports.BACKGROUND_PENDING_TEXT = chat.BACKGROUND_PENDING_TEXT;
module.exports.BACKGROUND_STILL_WAITING_TEXT = chat.BACKGROUND_STILL_WAITING_TEXT;
