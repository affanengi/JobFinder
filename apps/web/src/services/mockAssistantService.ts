import { StagedActionIntent, CanonicalActionStatus } from '../components/assistant/types';

export class MockAssistantService {
  /**
   * Process a mock chat turn with realistic tool invocation and action staging.
   */
  public static async sendMessage(
    messageText: string,
    _contextSummary: string = ''
  ): Promise<{ replyText: string; stagedAction?: StagedActionIntent; toolActivity?: { toolName: string; status: 'running' | 'completed' | 'failed'; summary?: string } }> {
    // Simulate brief network latency
    await new Promise((res) => setTimeout(res, 800));

    const lower = messageText.toLowerCase();

    // 1. Calendar Scheduling Scenario
    if (lower.includes('interview') || lower.includes('calendar') || lower.includes('schedule') || lower.includes('meeting')) {
      const now = new Date();
      const tomorrow = new Date(now.getTime() + 24 * 60 * 60 * 1000);
      tomorrow.setHours(14, 0, 0, 0);
      const endTomorrow = new Date(tomorrow.getTime() + 45 * 60 * 1000);

      const hasConflict = lower.includes('conflict');

      const stagedAction: StagedActionIntent = {
        actionId: `act_cal_${Date.now()}`,
        category: 'CALENDAR',
        actionType: 'CREATE_EVENT',
        status: 'STAGED',
        summary: 'Technical Screen: Senior Backend Engineer @ Stripe',
        truthLockGrounded: true,
        approvalTicket: `tkt_cal_mock_${Date.now()}`,
        expiresAt: new Date(Date.now() + 180 * 1000).toISOString(),
        parameters: {
          summary: 'Technical Screen: Senior Backend Engineer @ Stripe',
          start_time_iso: tomorrow.toISOString(),
          end_time_iso: endTomorrow.toISOString(),
          attendees: ['sarah.lin@stripe.com', 'candidate@jobfinder.io'],
          location: 'Google Meet (link auto-generated upon confirm)',
          has_conflict: hasConflict,
          conflict_event_title: hasConflict ? 'Team Standup Sync' : undefined,
          conflict_event_time: hasConflict ? '2:00 PM – 2:30 PM' : undefined,
          timezone: Intl.DateTimeFormat().resolvedOptions().timeZone,
        },
      };

      return {
        replyText: `I checked your calendar availability for tomorrow afternoon. ${
          hasConflict
            ? '⚠️ Notice: You have an existing overlap with **Team Standup Sync**. Please inspect the conflict warning before approving.'
            : 'Your afternoon slot is completely clear.'
        }\n\nI have prepared the calendar invitation below. Review the attendees, timeslot, and timezone to approve execution.`,
        stagedAction,
        toolActivity: {
          toolName: 'check_calendar_availability',
          status: 'completed',
          summary: 'Scanned 3 free/busy slots on primary Google Calendar',
        },
      };
    }

    // 2. Gmail Outreach / Follow-up Scenario
    if (lower.includes('email') || lower.includes('outreach') || lower.includes('draft') || lower.includes('recruiter') || lower.includes('follow-up')) {
      const stagedAction: StagedActionIntent = {
        actionId: `act_gmail_${Date.now()}`,
        category: 'GMAIL',
        actionType: 'SEND_EMAIL',
        status: 'STAGED',
        summary: 'Follow-Up: Technical Interview Availability - Stripe Senior Backend Role',
        truthLockGrounded: true,
        approvalTicket: `tkt_gmail_mock_${Date.now()}`,
        expiresAt: new Date(Date.now() + 180 * 1000).toISOString(),
        parameters: {
          to_email: 'sarah.lin@stripe.com',
          subject: 'Re: Interview Confirmation & Availability — Senior Backend Engineer',
          body_html: `Hi Sarah,\n\nThank you for reaching out regarding the Senior Backend Engineer role at Stripe. I would be glad to connect for the technical discussion.\n\nI am available tomorrow between 2:00 PM – 4:00 PM IST or Thursday morning after 10:00 AM IST. Looking forward to speaking with the team.\n\nBest regards,\nCandidate`,
          thread_id: 'thread_stripe_mock_01',
        },
      };

      return {
        replyText: `I have drafted an outreach email grounded in your verified **Master Profile** information and availability.\n\nThis draft is stored **in-app** in your JobFinder drafts vault. Review the recipient, subject line, and body below. Approving will send it from your connected Gmail account.`,
        stagedAction,
        toolActivity: {
          toolName: 'search_candidate_profile',
          status: 'completed',
          summary: 'Verified candidate availability and contact email against Master Profile',
        },
      };
    }

    // 3. Google Drive Archive Scenario
    if (lower.includes('drive') || lower.includes('upload') || lower.includes('resume') || lower.includes('archive')) {
      const stagedAction: StagedActionIntent = {
        actionId: `act_drive_${Date.now()}`,
        category: 'DRIVE',
        actionType: 'UPLOAD_RESUME',
        status: 'STAGED',
        summary: 'Archive Tailored Resume: Stripe_Senior_Backend_v4.pdf',
        truthLockGrounded: true,
        approvalTicket: `tkt_drive_mock_${Date.now()}`,
        expiresAt: new Date(Date.now() + 180 * 1000).toISOString(),
        parameters: {
          file_name: 'Stripe_Senior_Backend_Engineer_Tailored.pdf',
          file_size: '148 KB',
          mime_type: 'application/pdf',
          target_folder: 'JobFinder AI / Applications / Stripe',
        },
      };

      return {
        replyText: `I have prepared your tailored resume for archiving in your Google Drive under the **Stripe Applications** directory.\n\nJobFinder operates strictly within the secure \`drive.file\` scope and only writes to app-designated folders. Review details below to approve upload.`,
        stagedAction,
        toolActivity: {
          toolName: 'stage_upload_resume',
          status: 'completed',
          summary: 'Packaged PDF snapshot from Tailored Resumes store',
        },
      };
    }

    // 4. Default Informational Career Query
    return {
      replyText: `Based on your **Master Profile** and active applications:\n\n* **Active Applications:** 3 roles in progress (Stripe, Google, Meta).\n* **Recent Activity:** You had a technical screen scheduled with Stripe.\n* **Skills Grounding:** Distributed Systems, Python, React, PostgreSQL.\n\nFeel free to ask me to draft a follow-up email, check calendar slots, or archive your resume.`,
      toolActivity: {
        toolName: 'search_applications',
        status: 'completed',
        summary: 'Queried user applications database',
      },
    };
  }

  /**
   * Simulate executing a staged action with realistic status progression.
   */
  public static async executeAction(
    actionId: string,
    _ticket: string
  ): Promise<{ status: CanonicalActionStatus; providerId?: string; externalLink?: string; failureReason?: string }> {
    // 1. Simulate worker lease claiming & dispatch (1.2s delay)
    await new Promise((res) => setTimeout(res, 1200));

    // Handle intentional mock failure or reconciliation test triggers
    if (actionId.includes('fail')) {
      return {
        status: 'FAILED',
        failureReason: 'Mock execution failed: Simulated upstream provider 503 timeout.',
      };
    }

    if (actionId.includes('reconcile')) {
      return {
        status: 'UNCERTAIN_NEEDS_RECONCILIATION',
        failureReason: 'Network socket closed unexpectedly before response was acknowledged.',
      };
    }

    // Default: Clean 200 Success
    return {
      status: 'SUCCEEDED',
      providerId: `prov_${Date.now()}`,
      externalLink: 'https://calendar.google.com',
    };
  }
}
