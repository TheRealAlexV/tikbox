// ---------------------------------------------------------------------------
// VENDORED, TEMPORARILY PATCHED COPY of tiktok-live-connector's legacy shim.
//
// Source:  tiktok-live-connector@2.5.0, dist/legacy.js (AGPL-3.0; the upstream
//          LICENSE ships next to this file as tiktok-live-connector-LICENSE).
// Copied:  2026-12-09 from node_modules/tiktok-live-connector/dist/legacy.js.
//
// Upstream defect: proto v3's WebcastRoomUserSeqMessage carries `ranks`, but the
// simplifier reads `ranksList` (the v2 field) and calls
// `topViewers.map(...)` on the resulting `undefined`. The throw happens inside
// `processProtoMessageFetchResult`'s `messages.forEach` with no per-message
// catch, so the rest of that fetch batch is never emitted: likes and chats
// queued behind a room-user frame are silently lost every ~3 s on a live room.
//
// Patch 1: `getTopViewerAttributes` returns [] for any non-array input, and the
// call site falls back to the v3 `ranks` field, so a v3 room-user frame yields
// top-viewer data instead of throwing.
//
// Patch 2: the per-message dispatch below is wrapped in a try/catch PER MESSAGE,
// so one unfamiliar throw costs that one message instead of every message queued
// behind it. A drop is never silent: it is counted in the exported
// `messageDropStats` and reported once through the connection's existing `error`
// event with `code: 'message_dropped'`, carrying the message type and an error
// signature (error name + first stack frame), never the payload.
//
// Patch 3: the `WebcastEmoteChatMessage` simplifier tolerates a missing or
// non-array `emoteList` and a missing `image.urlList`, so a malformed sticker
// degrades to an emote with no image instead of costing the message.
//
// Patch 4: `WebcastSocialMessage` reads the follow/share discriminator from the
// v3 field name (`common.displayText.key`, lifted onto the object as `key`) not
// the v2 `displayType` it no longer carries, so `follow`/`share` actually fire;
// an absent/unknown marker emits `socialUnclassified` instead of guessing. A
// `WebcastSubNotifyMessage` case emits `subscribe` (it never had one, so
// `subscribe` could not fire at all).
//
// Patch 5: `WebcastGiftMessage` lifts the recipient off the v3 `toUser` struct
// (v3.d.ts:6976) onto `toUserId`/`toUsername`/`toNickname` and drops the bulky
// User object, which nothing upstream ever read, so a guest-to-guest gift was
// indistinguishable from a gift to the anchor. An absent or malformed `toUser`
// leaves all three undefined and the gift message itself intact: the sender is
// never substituted for the recipient.
//
// This is a temporary vendor. Delete this file, drop ingest/vendor/, and switch
// the import in src/index.js back to `tiktok-live-connector/legacy` once
// upstream guards getTopViewerAttributes and reads `ranks`. Diff against the
// installed dist/legacy.js is exactly the header, the room-user case, the
// getTopViewerAttributes guard, the per-message drop guard, the emote case, the
// social follow/share discriminator, the subscribe case, the gift recipient
// lift, and the two co-host/guest-box link cases.
// ---------------------------------------------------------------------------
import { TikTokLiveConnection } from "tiktok-live-connector";
//#region src/lib/client/legacy/data-converter.ts
/**
* This ugly function brings the nested protobuf objects to a flat level
* In addition, attributes in "Long" format are converted to strings (e.g. UserIds)
* This makes it easier to handle the data later, since some libraries have problems to serialize this protobuf specific data.
*/
function simplifyObject(type, originalObject) {
	const simplify = (fn) => fn(originalObject);
	if (originalObject.user) originalObject = simplify((webcastObject) => {
		Object.assign(webcastObject, getUserAttributes(webcastObject.user));
		delete webcastObject.user;
		return webcastObject;
	});
	if (originalObject.common) originalObject = simplify((webcastObject) => {
		Object.assign(webcastObject, webcastObject.common.displayText);
		delete webcastObject.common.displayText;
		Object.assign(webcastObject, webcastObject.common);
		delete webcastObject.common;
		return webcastObject;
	});
	switch (type) {
		case "WebcastQuestionNewMessage":
			originalObject = simplify((webcastObject) => {
				Object.assign(webcastObject, webcastObject.details);
				delete webcastObject.details;
				return webcastObject;
			});
			break;
		case "WebcastRoomUserSeqMessage":
			originalObject = simplify((webcastObject) => {
				// PATCH: proto v3 carries `ranks`; only v2 carried `ranksList`.
				webcastObject.topViewers = getTopViewerAttributes(webcastObject.ranksList ?? webcastObject.ranks);
				delete webcastObject.ranksList;
				delete webcastObject.ranks;
				return webcastObject;
			});
			break;
		case "WebcastLinkMicBattle":
			originalObject = simplify((webcastObject) => {
				const battleUsers = [];
				Object.values(webcastObject.anchorsInfo).forEach((anchor) => {
					if (anchor.value) battleUsers.push(getUserAttributes(anchor.user));
				});
				webcastObject.battleUsers = battleUsers;
				return webcastObject;
			});
			break;
		case "WebcastGiftMessage":
			originalObject = simplify((webcastObject) => {
				webcastObject.repeatEnd = !!webcastObject.repeatEnd;
				webcastObject.gift = {
					gift_id: webcastObject.giftId,
					repeat_count: webcastObject.repeatCount,
					repeat_end: webcastObject.repeatEnd ? 1 : 0,
					gift_type: webcastObject.giftDetails?.giftType
				};
				if (webcastObject.giftDetails?.giftImage?.url?.length) webcastObject.giftPictureUrl = webcastObject.giftDetails.giftImage.url[0];
				if (webcastObject.giftDetails) {
					Object.assign(webcastObject, webcastObject.giftDetails);
					delete webcastObject.giftDetails;
				}
				if (webcastObject.giftExtra) {
					if (webcastObject.giftExtra.toUserId) {
						webcastObject.receiverUserId = webcastObject.giftExtra.toUserId;
						delete webcastObject.giftExtra.toUserId;
					}
					if (webcastObject.giftExtra.sendGiftSendMessageSuccessMs) {
						webcastObject.timestamp = parseInt(webcastObject.giftExtra.sendGiftSendMessageSuccessMs);
						delete webcastObject.giftExtra.sendGiftSendMessageSuccessMs;
					}
					Object.assign(webcastObject, webcastObject.giftExtra);
					delete webcastObject.giftExtra;
				}
				// PATCH: proto v3 carries the recipient as `toUser` (v3.d.ts:6976), a
				// whole User struct that nothing upstream reads, so a gift from one
				// boxed guest to another looked identical to a gift to the anchor.
				// Lift the three stored fields and drop the rest. `toUser` stays
				// absent-safe: a gift with no recipient keeps no recipient fields and
				// is still emitted. `user` (the sender) is already flattened above by
				// getUserAttributes, so it can never be mistaken for the recipient.
				if (webcastObject.toUser && typeof webcastObject.toUser === "object") {
					const toUser = webcastObject.toUser;
					// `id` decodes to the string "0" when it is unset (ts-proto default),
					// so "0" means "no identity", not a user.
					const toUserId = toUser.idStr || (toUser.id && toUser.id !== "0" ? toUser.id : "");
					if (toUserId) webcastObject.toUserId = toUserId;
					if (toUser.displayId) webcastObject.toUsername = toUser.displayId;
					if (toUser.nickname) webcastObject.toNickname = toUser.nickname;
				}
				delete webcastObject.toUser;
				if (webcastObject.monitorExtra?.indexOf("{") === 0) try {
					webcastObject.monitorExtra = JSON.parse(webcastObject.monitorExtra);
				} catch (err) {
					console.warn("Failed to parse monitorExtra JSON:", err);
				}
				return webcastObject;
			});
			break;
		case "WebcastChatMessage":
			originalObject = simplify((webcastObject) => {
				webcastObject.emotes = webcastObject.emotes.map((emote) => ({
					emoteId: emote.emote?.emoteId,
					emoteImageUrl: emote.emote?.image?.imageUrl,
					placeInComment: emote.placeInComment
				}));
				return webcastObject;
			});
			break;
		case "WebcastEmoteChatMessage":
			originalObject = simplify((webcastObject) => {
				// PATCH: a message with no (or a non-array) emoteList must degrade to
				// an empty list, not a throw. Upstream's `.map` costs the whole
				// message to the per-message guard and the emote is never emitted.
				const emoteList = Array.isArray(webcastObject.emoteList) ? webcastObject.emoteList : [];
				webcastObject.emotes = emoteList.map((emote) => ({
					emoteId: emote?.emoteId,
					emoteImageUrl: emote?.image?.urlList?.[0]
				}));
				return webcastObject;
			});
			break;
	}
	return originalObject;
}
function getUserAttributes(webcastUser) {
	webcastUser ||= {};
	const userAttributes = {
		userId: webcastUser.idStr?.toString(),
		secUid: webcastUser.secUid?.toString(),
		uniqueId: webcastUser.displayId !== "" ? webcastUser.displayId : void 0,
		nickname: webcastUser.nickname !== "" ? webcastUser.nickname : void 0,
		profilePictureUrl: getPreferredPictureFormat(webcastUser.avatarLarge),
		followRole: webcastUser.followInfo?.followStatus,
		userBadges: mapBadges(webcastUser.badgeList),
		userSceneTypes: webcastUser.badgeList?.map((x) => x?.sceneType || 0),
		userDetails: {
			createTime: webcastUser.createTime?.toString(),
			bioDescription: webcastUser.bioDescription,
			profilePictureUrls: webcastUser.avatarLarge?.urlList?.[0]
		}
	};
	if (webcastUser.followInfo) userAttributes.followInfo = {
		followingCount: webcastUser.followInfo.followingCount,
		followerCount: webcastUser.followInfo.followerCount,
		followStatus: webcastUser.followInfo.followStatus,
		pushStatus: webcastUser.followInfo.pushStatus
	};
	userAttributes.isModerator = userAttributes.userBadges.some((x) => x.type && x.type.toLowerCase().includes("moderator") || x.badgeSceneType === 1);
	userAttributes.isNewGifter = userAttributes.userBadges.some((x) => x.type && x.type.toLowerCase().includes("live_ng_"));
	userAttributes.isSubscriber = userAttributes.userBadges.some((x) => x.url && x.url.toLowerCase().includes("/sub_") || x.badgeSceneType === 4 || x.badgeSceneType === 7);
	userAttributes.topGifterRank = userAttributes.userBadges.find((x) => x.url && x.url.includes("/ranklist_top_gifter_"))?.url.match(/(?<=ranklist_top_gifter_)(\d+)(?=.png)/g)?.map(Number)[0] ?? null;
	userAttributes.gifterLevel = userAttributes.userBadges.find((x) => x.badgeSceneType === 8)?.level || 0;
	userAttributes.teamMemberLevel = userAttributes.userBadges.find((x) => x.badgeSceneType === 10)?.level || 0;
	return userAttributes;
}
function getEventAttributes(event) {
	if (event.msgId) event.msgId = event.msgId.toString();
	if (event.createTime) event.createTime = event.createTime.toString();
	return event;
}
function getTopViewerAttributes(topViewers) {
	// PATCH: v3 room-user frames can omit the rank list entirely; the upstream
	// `.map` on undefined is the throw that killed the whole fetch batch.
	if (!Array.isArray(topViewers)) return [];
	return topViewers.map((viewer) => {
		return {
			user: viewer.user ? getUserAttributes(viewer.user) : null,
			coinCount: viewer.coinCount ? parseInt(viewer.coinCount) : 0
		};
	});
}
function mapBadges(badges) {
	let simplifiedBadges = [];
	if (Array.isArray(badges)) badges.forEach((innerBadges) => {
		let badgeSceneType = innerBadges.badgeSceneType;
		if (Array.isArray(innerBadges.badges)) innerBadges.badges.forEach((badge) => {
			simplifiedBadges.push(Object.assign({ badgeSceneType }, badge));
		});
		if (Array.isArray(innerBadges.imageBadges)) innerBadges.imageBadges.forEach((badge) => {
			if (badge && badge.image && badge.image.url) simplifiedBadges.push({
				type: "image",
				badgeSceneType,
				displayType: badge.displayType,
				url: badge.image.url
			});
		});
		if (innerBadges.privilegeLogExtra?.level && innerBadges.privilegeLogExtra?.level !== "0") simplifiedBadges.push({
			type: "privilege",
			privilegeId: innerBadges.privilegeLogExtra.privilegeId,
			level: parseInt(innerBadges.privilegeLogExtra.level),
			badgeSceneType: innerBadges.badgeSceneType
		});
	});
	return simplifiedBadges;
}
function getPreferredPictureFormat(pictureUrls) {
	if (!pictureUrls || !Array.isArray(pictureUrls) || !pictureUrls.length) return null;
	return pictureUrls.find((x) => x.includes("100x100") && x.includes(".webp")) || pictureUrls.find((x) => x.includes("100x100") && x.includes(".jpeg")) || pictureUrls.find((x) => !x.includes("shrink")) || pictureUrls[0];
}
//#endregion
//#region TikBox patch 2: per-message drop accounting
/**
 * Counts messages dropped by patch 2. Exported so a caller (or an operator
 * reading a status frame) can see how many messages were lost without parsing
 * logs. Shape: { dropped: number, byMethod: { [method]: number } }.
 */
var messageDropStats = { dropped: 0, byMethod: Object.create(null) };

// Error NAME plus the first stack frame only. Frames carry file:line:col, never
// message data, so no payload value can leak into a log line through this.
function errorSignature(error) {
	const errorName = (error && typeof error.name === "string" && error.name) || "Error";
	const frame = String((error && error.stack) || "").split("\n").find((line) => /^\s+at\s/.test(line));
	return `${errorName} at ${frame ? frame.trim().replace(/^at\s+/, "") : "unknown"}`;
}

function reportDroppedMessage(connection, message, error) {
	let method = null;
	try {
		if (typeof message?.method === "string") method = message.method;
	} catch {
		// An unreadable method is itself a reason this message cannot be handled.
	}
	const signature = errorSignature(error);
	const key = method || "unknown";
	messageDropStats.dropped += 1;
	messageDropStats.byMethod[key] = (messageDropStats.byMethod[key] || 0) + 1;
	const diagnostic = new Error(`[legacy] dropped ${key} message (${signature})`);
	diagnostic.code = "message_dropped";
	diagnostic.messageType = method;
	diagnostic.signature = signature;
	// An EventEmitter "error" with no listener throws, which would defeat the
	// point of the catch. A listening caller gets the diagnostic; a caller that
	// does not still has messageDropStats.
	if (connection.listenerCount("error") > 0) connection.emit("error", diagnostic);
}
//#endregion
//#region src/lib/client/legacy/index.ts
/**
* The legacy WebcastPushConnection class for backwards compatibility.
* @deprecated Use TikTokLiveConnection instead.
*/
var WebcastPushConnection = class extends TikTokLiveConnection {
	async processProtoMessageFetchResult(fetchResult) {
		fetchResult.messages.forEach((message) => {
			this.emit("rawData", message.method, message.payload);
		});
		fetchResult.messages.forEach((message) => {
			try {
				this.dispatchLegacyMessage(message);
			} catch (error) {
				reportDroppedMessage(this, message, error);
			}
		});
	}
	// Body of one message, called under the per-message catch above. Anything
	// throwing in here costs this message only.
	dispatchLegacyMessage(message) {
		let simplifiedObj = simplifyObject(message.method, message.decodedData?.data || {});
		this.emit("decodedData", message.method, simplifiedObj, message.payload);
		switch (message.method) {
			case "WebcastControlMessage":
				const action = (message.decodedData?.data)?.action;
				if (action !== void 0 && [3, 4].includes(action)) {
					this.emit("streamEnd", { action });
					this.disconnect().catch(() => {});
				}
				break;
			case "WebcastRoomUserSeqMessage":
				this.emit("roomUser", simplifiedObj);
				break;
			case "WebcastChatMessage":
				this.emit("chat", simplifiedObj);
				break;
			case "WebcastMemberMessage":
				this.emit("member", simplifiedObj);
				break;
			case "WebcastGiftMessage":
				if (Array.isArray(this.availableGifts) && simplifiedObj.giftId) simplifiedObj.extendedGiftInfo = this.availableGifts.find((x) => x.id === simplifiedObj.giftId);
				this.emit("gift", simplifiedObj);
				break;
			case "WebcastSocialMessage": {
				this.emit("social", simplifiedObj);
				// PATCH: proto v3's Text has no `displayType` (that was v2 field 1);
				// it was renamed to `key`, same wire number and string type. The
				// simplifier lifts `common.displayText` onto the object, so `key`
				// is the marker that separates follow from share. TikTokLive's
				// proto_utils.common_display_type documents the rename. An absent
				// or unknown marker is never guessed: it is counted instead, so a
				// silent zero cannot pass for "nobody followed".
				const socialMarker = typeof simplifiedObj.key === "string" ? simplifiedObj.key : typeof simplifiedObj.displayType === "string" ? simplifiedObj.displayType : "";
				const socialKind = socialMarker.toLowerCase();
				if (socialKind.includes("follow")) this.emit("follow", simplifiedObj);
				else if (socialKind.includes("share")) this.emit("share", simplifiedObj);
				else this.emit("socialUnclassified", simplifiedObj);
				break;
			}
			case "WebcastSubNotifyMessage":
				// PATCH: v3 carries subscriptions in WebcastSubNotifyMessage (v2's
				// `WebcastUserSeqMessage` has no subscribe fields in this proto).
				// `subMonth` is the month count the connector reads as the tier.
				this.emit("subscribe", simplifiedObj);
				break;
			case "WebcastLikeMessage":
				this.emit("like", simplifiedObj);
				break;
			case "WebcastQuestionNewMessage":
				this.emit("questionNew", simplifiedObj);
				break;
			case "WebcastLinkMicBattle":
				this.emit("linkMicBattle", simplifiedObj);
				break;
			case "WebcastLinkMicArmies":
				this.emit("linkMicArmies", simplifiedObj);
				break;
			case "WebcastLiveIntroMessage":
				this.emit("liveIntro", simplifiedObj);
				break;
			case "WebcastEmoteChatMessage":
				this.emit("emote", simplifiedObj);
				break;
			case "WebcastBarrageMessage": {
				this.emit("barrage", simplifiedObj);
				const displayTypes = [
					simplifiedObj.content?.displayType,
					simplifiedObj.commonBarrageContent?.displayType,
					simplifiedObj.displayType
				].filter((v) => typeof v === "string" && v.length > 0).map((v) => v.toLowerCase());
				if (displayTypes.some((v) => v.includes("ttlive_superfan_commentnotif_superfanjoined"))) this.emit("superFanJoin", simplifiedObj);
				else if (displayTypes.some((v) => v.includes("ttlive_superfan"))) this.emit("superFan", simplifiedObj);
				break;
			}
			case "WebcastEnvelopeMessage":
				this.emit("envelope", simplifiedObj);
				if (simplifiedObj.displayType?.toLowerCase()?.includes("ttlive_superfanbox") || simplifiedObj.envelopeInfo?.businessType === 19) this.emit("superFanBox", simplifiedObj);
				break;
			// Co-host / multi-guest. The simplifier flattens one level and drops
			// the nested roster, seat list and per-user map these frames are
			// entirely made of, so the RAW decoded message is emitted: the
			// caller derives transitions from fields the simplifier would have
			// taken away. Emitted under `decodedData` too, unchanged.
			case "WebcastLinkLayerMessage":
				this.emit("linkLayer", message.decodedData?.data || {});
				break;
			case "WebcastLinkMicLayoutStateMessage":
				this.emit("linkMicLayout", message.decodedData?.data || {});
				break;
		}
	}
};
//#endregion
export { WebcastPushConnection, getEventAttributes, getPreferredPictureFormat, getTopViewerAttributes, mapBadges, messageDropStats, simplifyObject };

//# sourceMappingURL=legacy.js.map