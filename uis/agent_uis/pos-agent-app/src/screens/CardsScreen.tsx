import React, { useEffect, useState } from 'react';
import { View, Text, ScrollView, ActivityIndicator } from 'react-native';
import { apiClient } from '../api/APIClient';

export default function CardsScreen() {
  const [cards, setCards] = useState<any[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState('');
  useEffect(() => {
    (async () => {
      try {
        const res: any = await apiClient.get('/cards');
        const payload = res?.data ?? res;
        setCards(payload?.items || payload?.cards || payload?.data || []);
      } catch (e: any) {
        setError(e?.message || 'Unable to load cards');
        setCards([]);
      } finally { setLoading(false); }
    })();
  }, []);
  if (loading) return <ActivityIndicator style={{ marginTop: 40 }} />;
  return (
    <ScrollView contentContainerStyle={{ padding: 16 }}>
      {error ? <Text style={{ color: '#B00020', marginBottom: 12 }}>{error}</Text> : null}
      {cards.length === 0 && !error ? <Text>No cards found.</Text> : null}
      {cards.map((c: any, i: number) => (
        <View key={c.id || i} style={{ padding: 16, marginBottom: 12, borderRadius: 12, backgroundColor: '#fff' }}>
          <Text style={{ fontWeight: '700' }}>{c.brand || 'Card'} •••• {c.last4 || c.masked_pan?.slice(-4) || '----'}</Text>
          <Text>Status: {c.status || 'unknown'}</Text>
        </View>
      ))}
    </ScrollView>
  );
}
