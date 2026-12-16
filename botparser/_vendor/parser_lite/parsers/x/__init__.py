from time import monotonic
from typing import ClassVar

from msgspec import convert
import ujson

from ...utils.format import format_num
from ..base import (
    DOWNLOADER,
    BaseParser,
    ContentItem,
    MatchWithParams,
    ParseException,
    ParseResult,
    Platform,
    PlatformEnum,
    handle,
)
from .model import TweetEntry

# Public X web-client identifier and GraphQL parameters, adapted from upstream
# standalone 36e7624650395f54a298eecbbc45fcafe54955c2 (not an account credential).
V2_BEARER = (
    "Bearer AAAAAAAAAAAAAAAAAAAAANRILgAAAAAAnNwIzUejRCOuH5E6I8x"
    "nZz4puTs=1Zv7ttfk8LF81IUq16cHjhLTvJu4FA33AGWWjCpTnA"
)
FEATURES = (
    '{"creator_subscriptions_tweet_preview_api_enabled":true,"premium_content_api_read_enabled":false,'
    '"communities_web_enable_tweet_community_results_fetch":true,"c9s_tweet_anatomy_moderator_badge_enabled":true,'
    '"responsive_web_grok_analyze_button_fetch_trends_enabled":false,"responsive_web_grok_analyze_post_followups_enabled":true,'
    '"rweb_cashtags_composer_attachment_enabled":true,"responsive_web_jetfuel_frame":true,"rweb_sports_post_context_enabled":true,'
    '"responsive_web_grok_share_attachment_enabled":true,"responsive_web_grok_annotations_enabled":true,"articles_preview_enabled":true,'
    '"responsive_web_edit_tweet_api_enabled":true,"rweb_conversational_replies_downvote_enabled":false,'
    '"graphql_is_translatable_rweb_tweet_is_translatable_enabled":true,"view_counts_everywhere_api_enabled":true,'
    '"longform_notetweets_consumption_enabled":true,"responsive_web_twitter_article_tweet_consumption_enabled":true,'
    '"content_disclosure_indicator_enabled":true,"content_disclosure_ai_generated_indicator_enabled":true,'
    '"responsive_web_grok_show_grok_translated_post":true,"responsive_web_grok_analysis_button_from_backend":true,'
    '"post_ctas_fetch_enabled":false,"rweb_cashtags_enabled":true,"freedom_of_speech_not_reach_fetch_enabled":true,'
    '"standardized_nudges_misinfo":true,"tweet_with_visibility_results_prefer_gql_limited_actions_policy_enabled":true,'
    '"longform_notetweets_rich_text_read_enabled":true,"longform_notetweets_inline_media_enabled":false,'
    '"profile_label_improvements_pcf_label_in_post_enabled":true,"responsive_web_profile_redirect_enabled":true,'
    '"rweb_tipjar_consumption_enabled":false,"verified_phone_label_enabled":false,"responsive_web_nested_quote_preview_enabled":false,'
    '"responsive_web_grok_image_annotation_enabled":true,"responsive_web_grok_imagine_annotation_enabled":true,'
    '"responsive_web_grok_community_note_auto_translation_is_enabled":true,"responsive_web_graphql_timeline_navigation_enabled":true}'
)
FIELD_TOGGLES = (
    '{"withArticleRichContentState":true,"withArticlePlainText":false,"withArticleSummaryText":true,"withArticleVoiceOver":true}'
)


class XParser(BaseParser):
    platform: ClassVar[Platform] = Platform(name=PlatformEnum.X, display_name="X")
    guest_token_ttl: ClassVar[float] = 2 * 60 * 60

    def __init__(self):
        super().__init__()
        self._guest_token: str | None = None
        self._guest_token_created_at = 0.0

    async def ensure_guest_token(self) -> str:
        if (
            self._guest_token is None
            or monotonic() - self._guest_token_created_at >= self.guest_token_ttl
        ):
            # Production X rejects the plain httpx fingerprint. Reuse the
            # pinned browser client; keep authentication out of shared headers.
            response = await DOWNLOADER.client.post(
                "https://api.x.com/1.1/guest/activate.json",
                headers=self.headers | {"Authorization": V2_BEARER},
                use_curl_cffi=True,
            )
            self._check_status(response)
            try:
                token = response.json()["guest_token"]
                if not isinstance(token, str) or not token:
                    raise ValueError("guest_token missing")
            except (KeyError, TypeError, ValueError) as exc:
                raise ParseException("X guest activation returned invalid data") from exc
            self._guest_token = token
            self._guest_token_created_at = monotonic()
        return self._guest_token

    @staticmethod
    def _check_status(response) -> None:
        if not response.is_success:
            # Never put API bodies (potential credentials or private content)
            # into exceptions/logs. Rate limits are not retried.
            raise ParseException(f"X API HTTP {response.status_code}")

    def collect_data(self, raw: TweetEntry, is_repost: bool = False) -> ParseResult:
        tweet = raw.result.as_tweet
        legacy = tweet.legacy

        content: list[ContentItem] = [tweet.text]
        content.extend(legacy.medias)

        user = tweet.core.user_results.result

        repost = None
        repost_status = tweet.quoted_status_result or tweet.retweeted_status_result
        if not is_repost and repost_status:
            try:
                repost = self.collect_data(repost_status, True)
            except ValueError:
                pass  # Deleted/unavailable quoted posts do not hide the root post.

        return self.result(
            content=content,
            timestamp=legacy.time_local,
            author=self.create_author(
                name=user.core.name,
                avatar_url=user.avatar_url,
                description=user.description,
                id=user.core.screen_name,
            ),
            stats=self.create_stats(
                view_count=format_num(
                    int(tweet.views.count) if tweet.views.count is not None else None
                ),
                like_count=format_num(legacy.favorite_count),
                comment_count=format_num(legacy.reply_count),
                collect_count=format_num(legacy.bookmark_count),
                share_count=format_num(legacy.quote_count + legacy.retweet_count),
            ),
            url=f"https://x.com/{user.core.screen_name}/status/{tweet.rest_id}",
            repost=repost,
        )

    @handle("twitter.com", r"twitter.com/[0-9-a-zA-Z_]{1,20}/status/([0-9]+)")
    @handle("x.com", r"x.com/[0-9-a-zA-Z_]{1,20}/status/([0-9]+)")
    async def _parse(self, searched: MatchWithParams) -> ParseResult:
        tweet_id = searched[1]
        for attempt in range(2):
            response = await DOWNLOADER.client.get(
                "https://x.com/i/api/graphql/Xl0tsHf4AzflMRjbw9e70A/TweetResultByRestId",
                params={
                    "variables": ujson.dumps({
                        "tweetId": tweet_id,
                        "includePromotedContent": True,
                        "withBirdwatchNotes": True,
                        "withVoice": True,
                        "withCommunity": True,
                        "withV2Timeline": True,
                        "withQuickPromoteEligibilityTweetFields": True,
                    }),
                    "features": FEATURES,
                    "fieldToggles": FIELD_TOGGLES,
                },
                headers=self.headers | {
                    "Authorization": V2_BEARER,
                    "x-twitter-active-user": "yes",
                    "x-twitter-client-language": "zh-cn",
                    "x-guest-token": await self.ensure_guest_token(),
                },
                use_curl_cffi=True,
            )
            if response.status_code in (401, 403):
                self._guest_token = None
                if attempt == 0:
                    continue  # One refresh; still bounded by Bridge metadata timeout.
            self._check_status(response)
            break
        try:
            res = response.json()
            raw = res["data"]["tweetResult"]
            tweet = convert(raw, TweetEntry)
            if tweet.result.as_tweet.rest_id != tweet_id:
                raise ValueError("tweet ID mismatch")
            return self.collect_data(tweet)
        except (KeyError, TypeError, ValueError) as exc:
            raise ParseException("X post is unavailable or returned invalid data") from exc
