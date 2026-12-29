# ONYX Transfer for modules of ONYX Ecosystem

What other programs can do with ONYX Transfer once the user has [connected it with ONYX Hub](usage.md#connect-with-onyx-hub). How the connection fits into the application is in the [architecture notes](architecture.md#onyx-hub).

## The module `onyx.transfer`

| Action | Kind | Authorization | |
| --- | --- | --- | --- |
| `status` | query | standard | Version, receiver, queue, whether remote access is locked, what this version can do |
| `list_devices` | query | standard | Paired and visible devices |
| `get_statistics` | query | standard | How much was sent and received |
| `list_transfers`, `get_transfer` | query | standard | Only transfers that the caller has prepared |
| `prepare_files`, `prepare_folder` | command | standard | A draft. Nothing is sent, and the answer says nothing about the files |
| `cancel_transfer`, `pause_transfer`, `resume_transfer` | command | standard | Only own transfers |
| `start_transfer` | job | **explicit** | Waits for the user, starts once and follows the transfer |
| `inspect_transfer` | query | **explicit** | Whether an own draft can be sent, how many files it has and how large they are |
| `list_all_transfers`, `read_history` | query | **explicit** | Transfers of everybody, with names of files and devices |
| `manage_any_transfer` | command | **explicit** | Cancel, pause or resume any transfer |
| `approve_transfer`, `decline_transfer` | command | **operator** | The answer of the user. A yes names the `selection` that was shown |
| `attention` | query | **operator** | What waits for the user, for the Hub |
| `open` | command | standard | Show Transfer or one of its pages |

`open` exists only while the desktop application runs. A permission for the namespace, `call:onyx.transfer.*`, covers only the level `standard`.

| Event | Who gets it | Content |
| --- | --- | --- |
| `transfer_queued`, `transfer_started`, `transfer_paused`, `transfer_resumed`, `transfer_completed`, `transfer_cancelled`, `transfer_failed`, `approval_changed` | Everybody with the permission | ID, state and direction |
| `transfer_progress`, at most once per second | Everybody with the permission | Also progress and speed |
| `device_changed` | Everybody with the permission | ID of the device and whether it is available |
| `own_transfer_changed` | Only the module that has prepared the transfer, and the user | Everything that `get_transfer` returns, with names |

## Send a file

```mermaid
sequenceDiagram
    participant M as Module
    participant T as Transfer (sender)
    participant H as ONYX Hub
    participant R as Transfer (receiver)
    M->>T: prepare_files (recipients, files)
    T-->>M: transfer_id, waiting_for_approval
    M->>T: start_transfer (job)
    H->>T: attention
    Note over H: "Send Report.pdf to Laptop?"<br>with all paths, all devices<br>and the asking module
    H->>T: approve_transfer
    T->>R: offer, as always
    Note over R: the receiver accepts or declines
    T-->>M: progress and result of the job
```

```python
app.uses("call:onyx.transfer.prepare_files", reason="Prepares reports for sending")
app.uses("call:onyx.transfer.start_transfer", reason="Sends a report after your consent")

draft = app.call("onyx.transfer.prepare_files", {"recipients": [device_id], "files": [path]})
job = app.start_job("onyx.transfer.start_transfer", {"transfer_id": draft["transfer_id"]})
print(job.result()["state"])
```

## Rules

- **The user of this computer decides about every transfer that a module has prepared**, and sees every path and every device. If there are too many for ONYX Hub, the user can only agree in the window of ONYX Transfer, which shows all of them. The permission `start_transfer` does not replace this decision.
- **Preparing is not reading.** Before the user has agreed, a module gets the same answer for an existing file, a missing one and one that it may not read. Names, sizes and counts need the permission `inspect_transfer` or the consent of the user.
- **The receiver decides as before.** There is no action to accept something or to pair a device.
- **The owner is the caller that ONYX Core has verified.** No parameter can name another one. A foreign transfer looks the same as one that does not exist.
- **Only what was shown is sent.** If a file is changed or replaced after the decision, or a folder has other contents, the transfer ends without sending anything. The details are in the [architecture notes](architecture.md#what-the-user-agrees-to).
- **A transfer is started once**, and only after that has been recorded. If the Hub or the calling module ends, it goes on. When Core returns, the job of `start_transfer` follows the same transfer again. After an unclean end of ONYX Transfer the state is `interrupted`, and only the user or the owner resumes it.
- **A lock in ONYX Hub counts here.** It stops transfers, ends every question and every approval, and afterwards only the user resumes something: the owner gets the reason `not_approved`. If ONYX Core itself ends, ONYX Transfer uses no network until Core is back.
- **Limits:** 8 drafts per module and 64 in total, 256 files, 32 recipients. A question expires after 30 minutes, an approved transfer that nobody starts after 60 minutes.

## Reasons of refused calls

| Reason | Meaning |
| --- | --- |
| `locked` | Remote access is locked, or ONYX Core has not said yet that it is not |
| `not_approved` | The user has not agreed, or a lock has ended the approval |
| `not_shown` | The answer belongs to something else than what would be sent now |
| `cannot_send` | The selection cannot be sent. Only the user learns why |
| `not_saved` | The transfer could not be recorded, so nothing was sent |
| `declined`, `expired`, `failed` | How the transfer ended before it began |
