# Accounts and keys to create (starting from nothing)

Do these in order. Each one switches part of the system from mock to live; the rest keeps working in mock
mode meanwhile. Put every value in `.env` locally, or in the `<project>-<env>/app` secret in AWS Secrets Manager.
Never put keys in the brand YAML, in documents or in chat.

## Week 1: foundations

**1. AWS account** (owner: engineering)
- Create an AWS account or a sub-account under the company organisation, region `ap-south-1` (Mumbai).
- Create an IAM role for GitHub Actions with OIDC (ECR push, ECS update-service) and note its ARN.
- Optional but recommended: a domain or subdomain plus an ACM certificate (Slack needs HTTPS).

**2. Anthropic API key** (owner: engineering) → `ANTHROPIC_API_KEY`
- Create an organisation on the Anthropic Console, add billing, create a key for this project.
- Unlocks: trend naming, topic proposals, hooks, scripts, compliance review, feedback handling.

**3. GitHub repository** (owner: engineering)
- Push this code; set repository variables `AWS_REGION`, `AWS_DEPLOY_ROLE_ARN`, `ECR_REPOSITORY`,
  `ECS_CLUSTER`, `ECS_SERVICE` (values come from `terraform output`).

**4. Slack app for approvals** (owner: marketing + engineering) → `SLACK_BOT_TOKEN`, `SLACK_SIGNING_SECRET`, `SLACK_APPROVAL_CHANNEL`
- Create an app in the company workspace, bot scope `chat:write`, install it, invite it to the approval channel.
- Turn on Interactivity with request URL `https://<your-domain>/slack/actions`.

## Weeks 1–3: platform access (start early, reviews take time)

**5. YouTube** (owner: marketing owns the channel, engineering owns the project)
- Google Cloud project → enable YouTube Data API v3 → API key → `YOUTUBE_API_KEY` (research + competitors).
- OAuth client (web) → authorise once with the brand channel's Google account → refresh token →
  `YOUTUBE_OAUTH_CLIENT_ID/SECRET/REFRESH_TOKEN` (Shorts upload). Request a quota increase before scaling.

**6. Meta: Instagram + Facebook** (owner: marketing owns accounts, engineering owns the app)
- Instagram must be a professional (business) account linked to the Shoonya Facebook Page, in Meta Business Manager.
- Create a Meta developer app (business type), add Instagram and Facebook Login products.
- Submit App Review for content publishing, insights and public-content access (hashtag search, business discovery).
  Expect screencasts and a privacy policy URL.
- Generate a long-lived token → `META_ACCESS_TOKEN`, plus `INSTAGRAM_USER_ID` and `FACEBOOK_PAGE_ID`.
- Instagram downloads videos from a URL, so live publishing also needs `S3_BUCKET` (Terraform creates it).

**7. Avatar / voice vendor** (owner: marketing decides, engineering integrates)
- Shortlist 2–3 vendors with an API for avatar + voice + lip sync in 9:16. Test the same Hindi/Hinglish script on each.
- Fully synthetic avatar and voice: no consent agreement needed. A real person's face or voice: signed consent first,
  then set `avatar.real_person` and `avatar.consent_on_file` in the brand YAML.
- Implement `VendorAvatar.render` in `integrations/avatar.py` (create job → poll → download), set `AVATAR_VENDOR`, `AVATAR_API_KEY`.

## Later / optional

| Platform | What's needed | Status in code |
|---|---|---|
| X | Developer account, pay-per-use credits → `X_BEARER_TOKEN` | Research works; posting not built |
| LinkedIn | Company page admin, Community Management API approval | Posting not built |
| Reddit | Commercial API approval and contract from Reddit | Research client ready; keep off until approved |
| Google Trends | Licensed search-trends data provider | Adapter stub only |

## Before switching `force_mock` off in production

- [ ] Compliance team has signed off `compliance:` in the brand YAML (banned phrases, disclaimers, AI label wording)
- [ ] Product has filled `product_facts.approved_claims`
- [ ] Marketing has filled voice examples, competitors, posting windows, blackout dates and approvers
- [ ] Avatar persona approved by marketing
- [ ] One full test run in staging reviewed end to end, including a rejection and a revision
