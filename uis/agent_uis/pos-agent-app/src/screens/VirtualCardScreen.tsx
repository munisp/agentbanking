import React, { useEffect, useState } from 'react';
import { View, Text, TouchableOpacity, ActivityIndicator, ScrollView } from 'react-native';
import { apiClient } from '../api/APIClient';

export default function VirtualCardScreen() {
  const [card, setCard] = useState<any>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState('');
  const [busy, setBusy] = useState(false);
  const load = async () => {
    try {
      const res: any = await apiClient.get('/wallet/virtual-cards');
      const payload = res?.data ?? res;
      const items = payload?.items || payload?.cards || payload?.data || [];
      setCard(items[0] || null);
    } catch (e: any) { setError(e?.message || 'Unable to load virtual card'); }
    finally { setLoading(false); }
  };
  useEffect(() => { load(); }, []);
  const freeze = async () => {
    if (!card?.id) return;
    setBusy(true); setError('');
    try { await apiClient.post(`/wallet/virtual-cards/${card.id}/freeze`, {}); await load(); }
    catch (e: any) { setError(e?.message || 'Freeze failed'); }
    finally { setBusy(false); }
  };
  if (loading) return <ActivityIndicator style={{ marginTop: 40 }} />;
  return (
    <ScrollView contentContainerStyle={{ padding: 16 }}>
      {error ? <Text style={{ color: '#B00020', marginBottom: 12 }}>{error}</Text> : null}
      {!card ? <Text>No virtual card is provisioned for this account.</Text> : (
        <View style={{ padding: 20, borderRadius: 16, backgroundColor: '#111827' }}>
          <Text style={{ color: '#fff', fontSize: 18, letterSpacing: 2 }}>{card.masked_pan || `•••• •••• •••• ${card.last4 || '----'}`}</Text>
          <Text style={{ color: '#d1d5db', marginTop: 8 }}>Status: {card.status || 'unknown'}</Text>
          <TouchableOpacity disabled={busy} onPress={freeze} style={{ marginTop: 16, padding: 12, backgroundColor: '#374151', borderRadius: 8 }}>
            <Text style={{ color: '#fff', textAlign: 'center' }}>{busy ? 'Working…' : 'Freeze card'}</Text>
          </TouchableOpacity>
          <Text style={{ color: '#9ca3af', marginTop: 10, fontSize: 12 }}>Unfreeze is not exposed by the backend; contact support.</Text>
        </View>
      )}
    </ScrollView>
  );
}
