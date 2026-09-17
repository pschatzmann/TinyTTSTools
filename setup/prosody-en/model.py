"""
Bidirectional-GRU sequence-labeling architecture for the English prosody
model -- MUST match src/TinyTTSTools/Prosody/ProsodyNeuralModel.h's
gruStep()/predict() exactly: single-layer nn.GRU run once forward and
once backward over the phoneme sequence (PyTorch's GRU gate order is
[reset, update, new], the same order gruStep() assumes), per-timestep
hidden states concatenated [fwd; bwd], and a plain Linear regression head.

Unlike setup/neural-en/model.py's G2P encoder-decoder, there is no decoder
loop here: the output is 1:1 aligned with the input phoneme sequence (one
target per phoneme), so a bidirectional encoder alone is enough -- and,
unlike G2P (which only needs left context, since English spelling reads
left-to-right), prosody genuinely needs right context too (e.g. phrase-
final lengthening depends on how many phonemes/words are left before the
next pause), which is exactly what the backward pass supplies.
"""
import torch
import torch.nn as nn

from vocab import NUM_PHONEMES, NUM_TARGETS


class ProsodyModel(nn.Module):
    def __init__(self, hidden_dim: int = 128, dropout: float = 0.0):
        super().__init__()
        self.hidden_dim = hidden_dim
        self.emb = nn.Embedding(NUM_PHONEMES, hidden_dim)
        # batch_first=False (default) -- sequences as [seq_len, batch, hidden]
        self.fwd_gru = nn.GRU(hidden_dim, hidden_dim, num_layers=1)
        self.bwd_gru = nn.GRU(hidden_dim, hidden_dim, num_layers=1)
        self.fc = nn.Linear(2 * hidden_dim, NUM_TARGETS)
        # Embedding dropout only -- see setup/neural-en/model.py's identical
        # comment: no-op in eval(), adds no parameters, purely a
        # training-time regularizer.
        self.emb_dropout = nn.Dropout(dropout)

    def forward(self, phoneme_ids, lengths):
        """phoneme_ids: [seq_len, batch] phoneme-vocab indices (no padding
        marker needed at inference, but training batches pad to the max
        length in the batch). lengths: [batch] true (unpadded) lengths.
        Returns [seq_len, batch, NUM_TARGETS] (last output dim: duration_ms,
        f0_start_ratio, f0_mid_ratio, f0_end_ratio, voicing -- voicing is
        raw logits here, sigmoid applied by the caller/loss, matching
        ProsodyNeuralModel.h applying sigmoid only to that one output)."""
        embedded = self.emb_dropout(self.emb(phoneme_ids))

        packed = nn.utils.rnn.pack_padded_sequence(
            embedded, lengths.cpu(), enforce_sorted=False)
        fwd_out, _ = self.fwd_gru(packed)
        fwd_out, _ = nn.utils.rnn.pad_packed_sequence(fwd_out)

        # Backward pass: reverse each sequence (respecting its own true
        # length, not the batch's padded length), run the same GRU
        # direction-wise, then reverse the outputs back -- equivalent to
        # nn.GRU(bidirectional=True)'s backward direction, but kept as an
        # explicit separate module so it exports as its own two weight
        # matrices (bwd_w_ih/bwd_w_hh), matching what
        # ProsodyNeuralModel.h's gruStep() calls a second time over the
        # sequence in reverse order rather than a fused bidirectional cell.
        flipped = _flip_padded(embedded, lengths)
        packed_bwd = nn.utils.rnn.pack_padded_sequence(
            flipped, lengths.cpu(), enforce_sorted=False)
        bwd_out, _ = self.bwd_gru(packed_bwd)
        bwd_out, _ = nn.utils.rnn.pad_packed_sequence(bwd_out)
        bwd_out = _flip_padded(bwd_out, lengths)

        combined = torch.cat([fwd_out, bwd_out], dim=-1)
        return self.fc(combined)


def _flip_padded(x, lengths):
    """x: [seq_len, batch, dim]. Reverses each batch element along dim 0
    up to its own true length, leaving any padding beyond that in place
    (so pack_padded_sequence still sees the real content first)."""
    out = x.clone()
    for b, length in enumerate(lengths.tolist()):
        out[:length, b] = x[:length, b].flip(0)
    return out
